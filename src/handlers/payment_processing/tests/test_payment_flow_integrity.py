import asyncio
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from bson.int64 import Int64
import requests
from aiogram import types

import config
import loader
from busines_logic import balance_recharge, referrals_managment
from core.db import promo, users
from enums.orders.order_status import OrderStatus
from handlers import setup
from handlers.balance_recharge import st4_choose_payment_method
from handlers.payment_processing import from_balance, from_card, from_telegram_stars
from handlers.payment_processing.tests.mongo_model import MemoryCollection
from handlers.unpaid_orders import pay_order as unpaid_pay
from utils.currencies import usd
from utils.payment_methods.SiteAPI import payment_status
from utils.states import AdminStates, BuyStars, NewOrder, Newsletter, Payment


def callback(data, message_id=100):
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=42), answer=AsyncMock(),
                           message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=message_id,
                                                   answer=AsyncMock(), delete=AsyncMock()))


@pytest.mark.asyncio
async def test_order_payment_message_replaces_recharge_fsm_data(monkeypatch):
    item = SimpleNamespace(user_id=42, order_status=OrderStatus.UNPAID, deleted=False,
                           backend_order_id=None, provider_submission_state=None)
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(unpaid_pay.orders_queue, 'get', AsyncMock(return_value=item))
    monkeypatch.setattr(unpaid_pay, 'send_payment_keyboard', AsyncMock(return_value=SimpleNamespace(message_id=200)))
    save = AsyncMock()
    monkeypatch.setattr(unpaid_pay.storage, 'set_data', save)
    state = AsyncMock()
    await unpaid_pay._(callback(unpaid_pay.callback_template + '42_N2'), state)
    assert save.await_args.kwargs == {'payment_purpose': 'order', 'payment_message_id': 200,
                                      'internal_order_id': '42_N2', 'message_with_order_info_id': 100}
    state.set_state.assert_awaited_once_with(Payment.choosing_method)


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose,message_id', [('order', 200), ('balance_recharge', 100), (None, 100)])
async def test_balance_callback_rejects_other_payment_message(monkeypatch, purpose, message_id):
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_balance.storage, 'get_data', AsyncMock(return_value={
        'payment_purpose': purpose, 'payment_message_id': message_id, 'internal_order_id': '42_N2',
    }))
    load_order = AsyncMock()
    monkeypatch.setattr(from_balance.orders_queue, 'get', load_order)
    debit = AsyncMock()
    monkeypatch.setattr(from_balance, 'pay_order', debit)
    event = callback('payment_method_internal_balance')
    await from_balance.pay_from_balance(event, AsyncMock())
    load_order.assert_not_awaited()
    debit.assert_not_awaited()
    event.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmed_recharge_method_message_uses_canonical_quote(monkeypatch):
    quote = usd.build_recharge_quote(10, 'USD', 98, 5)
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(st4_choose_payment_method.storage, 'get_data', AsyncMock(return_value={
        **quote, 'quote_token': 'token', 'amount': 1, 'amount_with_commission': 500,
        'internal_order_id': 'old_order',
    }))
    save = AsyncMock()
    monkeypatch.setattr(st4_choose_payment_method.storage, 'set_data', save)
    monkeypatch.setattr(st4_choose_payment_method, 'delete_messages', AsyncMock())
    event = callback('confirm_recharge:token')
    event.message.answer.return_value = SimpleNamespace(message_id=200)
    state = AsyncMock()
    await st4_choose_payment_method._(event, state)
    assert save.await_args.kwargs == {**quote, 'quote_token': 'token', 'payment_message_id': 200,
                                      'payment_purpose': 'balance_recharge'}
    state.set_state.assert_awaited_once_with(Payment.choosing_method)


@pytest.mark.asyncio
@pytest.mark.parametrize('handler,module', [(from_card.create_card_payment, from_card),
                                            (from_telegram_stars.handle_payment, from_telegram_stars)])
@pytest.mark.parametrize('purpose,message_id', [('balance_recharge', 200), ('order', 100), (None, 100)])
async def test_recharge_method_callback_rejects_stale_and_cross_flow(monkeypatch, handler, module, purpose, message_id):
    mock_data = {**usd.build_recharge_quote(10, 'USD', 98, 5), 'quote_token': 'new-quote',
                 'payment_purpose': purpose, 'payment_message_id': message_id}
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(module.storage, 'get_data', AsyncMock(return_value=mock_data))
    next_id = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(module, 'get_internal_order_id', next_id)
    monkeypatch.setattr(module.admin, 'save_payment', save)
    event = callback('payment_method_card' if module is from_card else 'payment_method_telegram_stars')
    await handler(event, AsyncMock())
    next_id.assert_not_awaited()
    save.assert_not_awaited()
    event.answer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('state', [NewOrder.waiting_for_url, BuyStars.waiting_for_amount,
                                   BuyStars.waiting_for_username, Newsletter.wait_for_message,
                                   AdminStates.waiting_for_balance_user_id, AdminStates.waiting_for_balance_amount])
async def test_successful_payment_selects_payment_handler_during_other_flows(state):
    setup()
    message = types.Message(message_id=1, date=datetime.now(UTC), chat=types.Chat(id=42, type='private'),
                            from_user=types.User(id=42, is_bot=False, first_name='User'),
                            successful_payment=types.SuccessfulPayment(
                                currency='XTR', total_amount=100, invoice_payload='invoice',
                                telegram_payment_charge_id='charge', provider_payment_charge_id=''))
    matching = []
    for handler in loader.dp.message.handlers:
        matches, _ = await handler.check(message, raw_state=state.state, bot=loader.bot)
        if matches:
            matching.append(handler.callback)
    assert matching[0] == from_telegram_stars.successful_payment_handler


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('required,ok', [(100, True), (101, False), (None, False)])
async def test_stars_precheckout_current_economic_floor(monkeypatch, legacy, required, ok):
    payment = {'user_id': 42, 'currency': 'XTR', 'amount_original': 100, 'amount_rub': 90}
    if not legacy:
        payment['invoice_amount_rub'] = 100
    monkeypatch.setattr(from_telegram_stars.admin, 'get_payment_info', AsyncMock(return_value=payment))
    reserve = AsyncMock(return_value=True)
    recalculate = AsyncMock(return_value=required)
    monkeypatch.setattr(from_telegram_stars.admin, 'reserve_stars_checkout', reserve)
    monkeypatch.setattr(from_telegram_stars, 'convert_to_stars', recalculate)
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    answer = AsyncMock()
    monkeypatch.setattr(from_telegram_stars.bot, 'answer_pre_checkout_query', answer)
    event = SimpleNamespace(id='checkout', invoice_payload=from_telegram_stars.template + 'S42_N1',
                            from_user=SimpleNamespace(id=42), currency='XTR', total_amount=100)
    await from_telegram_stars.pre_checkout_query_handler(event)
    recalculate.assert_awaited_once_with(90 if legacy else 100)
    assert reserve.await_count == int(ok)
    assert answer.await_args.kwargs['ok'] is ok


@pytest.mark.asyncio
@pytest.mark.parametrize('inviter_id', [42, 7, 8, -1])
async def test_invalid_referral_registration_does_not_mutate_users(monkeypatch, inviter_id):
    collection = MemoryCollection([{'id': 42, 'balance': 0.0}, {'id': 8, 'referrals': {}}])
    monkeypatch.setattr(loader, 'db_users', collection)
    notify = AsyncMock()
    monkeypatch.setattr(referrals_managment.bot, 'get_chat', notify)
    await referrals_managment.register_new_referral(inviter_id, 42)
    assert collection.documents == [{'id': 42, 'balance': 0.0}, {'id': 8, 'referrals': {}}]
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_inviter_receives_registered_referral_once(monkeypatch):
    collection = MemoryCollection([{'id': 42, 'balance': 0.0}, {'id': 7, 'balance': 0.0}])
    monkeypatch.setattr(loader, 'db_users', collection)
    monkeypatch.setattr(referrals_managment.bot, 'get_chat', AsyncMock(return_value=SimpleNamespace(full_name='User')))
    monkeypatch.setattr(referrals_managment.bot, 'send_message', AsyncMock())
    await referrals_managment.register_new_referral(7, 42)
    await referrals_managment.register_new_referral(7, 42)
    assert collection.documents[0]['invited_by'] == 7
    assert collection.documents[1]['referrals']['referral_list'] == [42]


def bind_db(monkeypatch, account_collection, admin_collection=None, promo_collection=None):
    transactions = MemoryCollection()
    monkeypatch.setattr(loader, 'db_users', account_collection)
    monkeypatch.setattr(loader, 'db', {'admin': admin_collection, 'promo': promo_collection,
                                      'balance_operation_receipts': MemoryCollection()})
    monkeypatch.setattr(loader, 'motor_client', {config.MONGO_DB_NAME: {'transactions': transactions}})
    return transactions


@pytest.mark.asyncio
@pytest.mark.parametrize('inviter_id', [42, 7, 8])
@pytest.mark.parametrize('existing_settlement', [False, True])
async def test_invalid_referral_settlement_preserves_customer_credit(monkeypatch, inviter_id, existing_settlement):
    payment_id = 'S42_N1'
    payment = {'user_id': 42, 'status': None, 'amount_rub': 100.0}
    if existing_settlement:
        payment['settlement'] = {'inviter_id': inviter_id, 'referral_amount_rub': 10.0}
    accounts = MemoryCollection([{'id': 42, 'balance': 0.0, 'invited_by': inviter_id},
                                 {'id': 8, 'referrals': {}}])
    admin_collection = MemoryCollection([{'payments_queue': True, 'payments': {payment_id: payment}},
                                         {'shop_settings': True, 'referral_deposit_reward_percent': 10}])
    rows = bind_db(monkeypatch, accounts, admin_collection=admin_collection)
    await balance_recharge.apply_payment_credit(42, 100, payment_id)
    await balance_recharge.apply_payment_credit(42, 100, payment_id)
    assert accounts.documents[0]['balance'] == 100.0
    assert accounts.documents[1] == {'id': 8, 'referrals': {}}
    assert len(rows.documents) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('existing_settlement', [False, True])
async def test_large_bson_inviter_id_receives_reward_once(monkeypatch, existing_settlement):
    inviter_id = Int64(5_000_000_000)
    payment_id = 'S42_N2'
    payment = {'user_id': 42, 'status': None, 'amount_rub': 100.0}
    if existing_settlement:
        payment['settlement'] = {'inviter_id': inviter_id, 'referral_amount_rub': 10.0}
    accounts = MemoryCollection([{'id': 42, 'balance': 0.0, 'invited_by': inviter_id},
                                 {'id': inviter_id, 'balance': 0.0}])
    admin_collection = MemoryCollection([{'payments_queue': True, 'payments': {payment_id: payment}},
                                         {'shop_settings': True, 'referral_deposit_reward_percent': 10}])
    rows = bind_db(monkeypatch, accounts, admin_collection=admin_collection)
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    await balance_recharge.apply_payment_credit(42, 100, payment_id)
    await balance_recharge.apply_payment_credit(42, 100, payment_id)
    assert [doc['balance'] for doc in accounts.documents] == [100.0, 10.0]
    assert len(rows.documents) == 2


@pytest.mark.asyncio
async def test_successful_stars_payment_without_invoice_message_still_credits(monkeypatch):
    payment_id = 'S42_N3'
    payment = {'user_id': 42, 'currency': 'XTR', 'amount_original': 100, 'amount_rub': 90}
    monkeypatch.setattr(from_telegram_stars.admin, 'get_payment_info', AsyncMock(return_value=payment))
    monkeypatch.setattr(from_telegram_stars.admin, 'bind_telegram_charge', AsyncMock(return_value=True))
    credit = AsyncMock()
    monkeypatch.setattr(from_telegram_stars, '_add_balance', credit)
    update_status = AsyncMock()
    monkeypatch.setattr(from_telegram_stars.admin, 'update_payment_status', update_status)
    monkeypatch.setattr(from_telegram_stars.admin, 'move_to_successful_payments', AsyncMock())
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_telegram_stars, 'return_to_menu', AsyncMock())
    event = SimpleNamespace(from_user=SimpleNamespace(id=42), answer=AsyncMock(),
                            successful_payment=SimpleNamespace(currency='XTR', total_amount=100,
                                                               telegram_payment_charge_id='charge',
                                                               invoice_payload=from_telegram_stars.template + payment_id))
    await from_telegram_stars.successful_payment_handler(event, AsyncMock())
    credit.assert_awaited_once_with(42, 90, payment_id)
    update_status.assert_awaited_once_with(payment_id, 'successful', 'charge')


@pytest.mark.asyncio
@pytest.mark.parametrize('seats', [1, 2])
async def test_promo_concurrent_new_users_cannot_exceed_cap(monkeypatch, seats):
    ids = [42, 43, 44, 45]
    accounts = MemoryCollection([{'id': i, 'balance': 0.0} for i in ids])
    collection = MemoryCollection([{'promo_name': 'test_promo', 'total_users': seats, 'remains': seats,
                                    'amount': 10.0, 'participants': [], 'completed': False}])
    rows = bind_db(monkeypatch, accounts, promo_collection=collection)
    barrier = asyncio.Barrier(len(ids))
    reads = 0
    find_one = collection.find_one

    async def first_read_at_same_time(query, projection=None):
        nonlocal reads
        doc = await find_one(query, projection)
        reads += 1
        if reads <= len(ids):
            await barrier.wait()
        return doc

    monkeypatch.setattr(collection, 'find_one', first_read_at_same_time)
    results = await asyncio.gather(*(promo.add_participant('test_promo', i) for i in ids))
    assert sum(results) == seats
    assert collection.documents[0]['remains'] == 0
    assert collection.documents[0]['completed'] is True
    assert len(collection.documents[0]['participants']) == seats
    assert sum(doc['balance'] for doc in accounts.documents) == 10.0 * seats
    assert len(rows.documents) == seats


@pytest.mark.asyncio
async def test_claimed_promo_credit_can_resume_after_transaction_failure(monkeypatch):
    accounts = MemoryCollection([{'id': 42, 'balance': 0.0}])
    collection = MemoryCollection([{'promo_name': 'test_promo', 'total_users': 1, 'remains': 1,
                                    'amount': 10.0, 'participants': [], 'completed': False}])
    rows = bind_db(monkeypatch, accounts, promo_collection=collection)
    rows.fail_next_upsert = True
    with pytest.raises(RuntimeError):
        await promo.add_participant('test_promo', 42)
    assert collection.documents[0]['remains'] == 0
    assert await promo.complete_pending_credit('test_promo', 42) is True
    assert await promo.complete_pending_credit('test_promo', 42) is False
    assert accounts.documents[0]['balance'] == 10.0
    assert len(rows.documents) == 1


@pytest.mark.asyncio
async def test_card_status_requires_verified_tls(monkeypatch):
    response = Mock()
    response.json.return_value = {'status': 'successful'}
    post = Mock(return_value=response)
    monkeypatch.setattr(payment_status.requests, 'post', post)
    assert await payment_status.get('payment') == 'successful'
    assert post.call_args.kwargs.get('verify', True) is True
    post.side_effect = requests.exceptions.SSLError('invalid certificate')
    assert await payment_status.get('payment') is None
    post.reset_mock()
    monkeypatch.setattr(config, 'DOMAIN_BASE_URL', 'http://example.test')
    assert await payment_status.get('payment') is None
    post.assert_not_called()
