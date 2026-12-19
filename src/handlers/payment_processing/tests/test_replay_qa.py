"""Adversarial replay tests backed by a tiny Mongo-shaped durable state model.

The model only implements the operations used below.  Its expected balance and
ledger assertions are calculated independently from the repository pipeline.
"""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
import loader
from busines_logic import balance_recharge
from core.db import users
from core.db.transactions import transactions
from handlers.new_order import st4_make_order as order_creation
from handlers.payment_processing import from_card, from_telegram_stars
from handlers.payment_processing.tests.mongo_model import (
    MemoryCollection,
    SimulatedCrash,
)


def bind_database(monkeypatch, admin_collection, user_collection, transaction_collection,
                  payment_charge_collection=None, balance_receipt_collection=None):
    if payment_charge_collection is None:
        payment_charge_collection = MemoryCollection()
    if balance_receipt_collection is None:
        balance_receipt_collection = MemoryCollection()
    monkeypatch.setattr(loader, 'db', {
        'admin': admin_collection, 'payment_charge_receipts': payment_charge_collection,
        'balance_operation_receipts': balance_receipt_collection,
        'main_orders_queue': MemoryCollection(),
    })
    monkeypatch.setattr(loader, 'db_users', user_collection)
    monkeypatch.setattr(loader, 'motor_client', {
        config.MONGO_DB_NAME: {'transactions': transaction_collection},
    })
    return balance_receipt_collection


def payment_database():
    payment_id = 'SW42_N001'
    admin_collection = MemoryCollection([
        {'payments_queue': True, 'payments': {payment_id: {
            'user_id': 42, 'amount_rub': 100.0, 'amount_original': 100.0,
            'currency': 'RUB', 'payment_purpose': 'balance_recharge', 'status': None,
        }}, 'successful_payments': {}},
        {'shop_settings': True, 'referral_deposit_reward_percent': 10},
    ])
    user_collection = MemoryCollection([
        {'id': 42, 'balance': 25.0, 'invited_by': 7},
        {'id': 7, 'balance': 10.0, 'referrals': {'total_reward': 2.0}, 'currency': 'RUB'},
    ])
    transaction_collection = MemoryCollection()
    return payment_id, admin_collection, user_collection, transaction_collection


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['before', 'after'])
async def test_each_database_await_can_crash_and_retry_converges(monkeypatch, phase):
    """Replay after every durable DB boundary keeps balances, referrals and ledger aligned."""
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    balance_receipt_collection = bind_database(
        monkeypatch, admin_collection, user_collection, transaction_collection,
    )
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(10.0, 'RUB')))

    # Discover the DB-await sequence from a successful run; each retry attempt is
    # then crashed once before or after one real repository operation.
    await balance_recharge.apply_payment_credit(42, 100.0, payment_id)
    operation_count = (len(admin_collection.calls) + len(user_collection.calls)
                       + len(transaction_collection.calls) + len(balance_receipt_collection.calls))
    assert operation_count > 0

    for point in range(1, operation_count + 1):
        payment_id, admin_collection, user_collection, transaction_collection = payment_database()
        balance_receipt_collection = bind_database(
            monkeypatch, admin_collection, user_collection, transaction_collection,
        )
        monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
        monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
        monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(10.0, 'RUB')))
        collections = (admin_collection, user_collection, transaction_collection, balance_receipt_collection)
        # One shared call number across collections mirrors a process-wide failpoint.
        calls = []
        for collection in collections:
            collection.calls = calls
        for collection in collections:
            collection.fail_at = point
            collection.fail_phase = phase
        with pytest.raises(SimulatedCrash):
            await balance_recharge.apply_payment_credit(42, 100.0, payment_id)
        for collection in collections:
            collection.fail_at = None
            collection.fail_phase = None

        await balance_recharge.apply_payment_credit(42, 100.0, payment_id)
        primary = user_collection.documents[0]
        inviter = user_collection.documents[1]
        assert primary['balance'] == 125.0
        assert inviter['balance'] == 20.0
        assert inviter['referrals']['total_reward'] == 12.0
        assert len(primary['credit_receipts']) == 1
        assert len(inviter['credit_receipts']) == 1
        assert len(transaction_collection.documents) == 2
        assert {doc['meta']['credit_operation_id'] for doc in transaction_collection.documents} == {
            f'payment:{payment_id}', f'referral:{payment_id}',
        }
        settlement = admin_collection.documents[0]['payments'][payment_id]['settlement']
        assert settlement == {'inviter_id': 7, 'referral_amount_rub': 10.0}


@pytest.mark.asyncio
async def test_credit_once_uses_atomic_pipeline_and_rejects_amount_rebinding(monkeypatch):
    collection = MemoryCollection([{'id': 42, 'balance': 0.0}])
    bind_database(monkeypatch, MemoryCollection(), collection, MemoryCollection())

    receipts = await asyncio.gather(*(
        users.credit_once(42, 12.34, 'payment:SW42_N002') for _ in range(32)
    ))
    assert {receipt['balance_after'] for receipt in receipts} == {12.34}
    assert collection.documents[0]['balance'] == 12.34
    assert len(collection.documents[0]['credit_receipts']) == 1
    query = collection.calls
    assert query.count('find_one_and_update') == 32
    _, filter_query, pipeline = collection.operations[0]
    import hashlib
    marker = f"credit_receipts.{hashlib.sha256(b'payment:SW42_N002').hexdigest()}"
    assert filter_query == {'id': 42, marker: {'$exists': False}}
    assert pipeline[0]['$set']['balance'] == {
        '$round': [{'$add': [{'$ifNull': ['$balance', 0]}, 12.34]}, 2],
    }
    assert pipeline[1]['$set'][marker] == {'amount': 12.34, 'balance_after': '$balance'}

    with pytest.raises(ValueError, match='amount mismatch'):
        await users.credit_once(42, 12.35, 'payment:SW42_N002')
    assert collection.documents[0]['balance'] == 12.34


@pytest.mark.asyncio
async def test_transaction_collection_initializes_sparse_unique_credit_index(monkeypatch):
    collection = MemoryCollection()
    monkeypatch.setattr(loader, 'motor_client', {
        config.MONGO_DB_NAME: {'transactions': collection},
    })

    await transactions.init()

    assert ('meta.credit_operation_id', True, True) in collection.indexes
    assert ('meta.manual_deposit_operation_id', True, True) in collection.indexes


@pytest.mark.asyncio
async def test_concurrent_invoice_ids_are_unique(monkeypatch):
    collection = MemoryCollection([{
        'user_id': 42, 'last_internal_order': '42_N00171',
    }])
    monkeypatch.setattr(loader, 'db_orders', collection)
    monkeypatch.setattr(loader, 'db', {
        'main_orders_queue': MemoryCollection(),
        'admin': MemoryCollection([{
            'payments_queue': True, 'payments': {},
            'successful_payments': {}, 'failed_payments': {},
        }]),
    })
    find_one = collection.find_one
    readers = asyncio.Barrier(2)

    async def read_same_previous_id(query, projection=None):
        result = await find_one(query, projection)
        if query == {'user_id': 42}:
            try:
                await asyncio.wait_for(readers.wait(), timeout=0.5)
            except TimeoutError:
                # A fixed allocator may no longer read the legacy last-ID field.
                pass
        return result

    monkeypatch.setattr(collection, 'find_one', read_same_previous_id)
    ids = await asyncio.gather(
        order_creation.get_internal_order_id(42),
        order_creation.get_internal_order_id(42),
    )

    assert len(set(ids)) == 2


@pytest.mark.asyncio
async def test_concurrent_payment_replays_settle_each_operation_once(monkeypatch):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(10.0, 'RUB')))

    await asyncio.gather(*(
        balance_recharge.apply_payment_credit(42, 100.0, payment_id) for _ in range(24)
    ))

    assert user_collection.documents[0]['balance'] == 125.0
    assert user_collection.documents[1]['balance'] == 20.0
    assert user_collection.documents[1]['referrals']['total_reward'] == 12.0
    assert len(transaction_collection.documents) == 2
    assert len(user_collection.documents[0]['credit_receipts']) == 1
    assert len(user_collection.documents[1]['credit_receipts']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('user_id,amount', [(99, 100.0), (42, 101.0)])
async def test_payment_credit_rejects_wrong_owner_or_amount(monkeypatch, user_id, amount):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)

    with pytest.raises(ValueError, match='Payment mismatch'):
        await balance_recharge.apply_payment_credit(user_id, amount, payment_id)

    assert user_collection.documents[0]['balance'] == 25.0
    assert user_collection.documents[1]['balance'] == 10.0
    assert transaction_collection.documents == []


@pytest.mark.asyncio
async def test_payment_quote_and_referral_settlement_are_frozen(monkeypatch):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    payment = admin_collection.documents[0]['payments'][payment_id]
    payment.update({
        'amount_rub': 95.0, 'amount_original': 1000.0,
        'input_currency': 'USD', 'input_amount': 10.0,
        'conversion_rate': '100', 'invoice_amount_rub': 1000.0,
        'credited_amount_rub': 95.0, 'credited_amount_display': 0.95,
    })
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(0.95, 'USD')))

    await balance_recharge.apply_payment_credit(42, 95.0, payment_id)
    # New user/referral settings and exchange quotes cannot rewrite this payment's
    # already persisted credit or settlement snapshot.
    admin_collection.documents[1]['referral_deposit_reward_percent'] = 70
    admin_collection.documents[1]['balance_recharge_commission'] = 90
    user_collection.documents[0]['invited_by'] = 99
    user_collection.documents[0]['currency'] = 'USD'
    payment['conversion_rate'] = '140'
    payment['credited_amount_display'] = 0.68
    await balance_recharge.apply_payment_credit(42, 95.0, payment_id)

    assert user_collection.documents[0]['balance'] == 120.0
    assert user_collection.documents[1]['balance'] == 19.5
    assert user_collection.documents[1]['referrals']['total_reward'] == 11.5
    assert admin_collection.documents[0]['payments'][payment_id]['settlement'] == {
        'inviter_id': 7, 'referral_amount_rub': 9.5,
    }
    primary = next(doc for doc in transaction_collection.documents
                   if doc['meta']['credit_operation_id'] == f'payment:{payment_id}')
    assert primary['amount'] == 95.0
    assert primary['meta']['conversion_rate'] == '100'
    assert primary['meta']['credited_amount_display'] == 0.95


@pytest.mark.asyncio
async def test_manual_deposit_crash_after_credit_is_repaired_without_second_credit(monkeypatch):
    admin_collection, user_collection, transaction_collection = (
        MemoryCollection(), MemoryCollection([{'id': 42, 'balance': 5.0}]), MemoryCollection(),
    )
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    transaction_collection.fail_at = 1
    transaction_collection.fail_phase = 'before'
    args = {'admin_id': 1, 'target_user': {'id': 42}, 'amount': 25.0,
            'operation_id': 'manual-stable-op'}

    with pytest.raises(SimulatedCrash):
        await balance_recharge.apply_manual_deposit(**args)
    transaction_collection.fail_at = None
    await balance_recharge.apply_manual_deposit(**args)

    assert user_collection.documents[0]['balance'] == 30.0
    assert len(user_collection.documents[0]['credit_receipts']) == 1
    assert len(transaction_collection.documents) == 1
    assert transaction_collection.documents[0]['balance_after'] == 30.0


@pytest.mark.asyncio
async def test_concurrent_manual_replays_do_not_need_the_handler_lock(monkeypatch):
    admin_collection, user_collection, transaction_collection = (
        MemoryCollection(), MemoryCollection([{'id': 42, 'balance': 5.0}]), MemoryCollection(),
    )
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    args = {'admin_id': 1, 'target_user': {'id': 42}, 'amount': 25.0,
            'operation_id': 'manual-race-op'}

    await asyncio.gather(*(balance_recharge.apply_manual_deposit(**args) for _ in range(24)))

    assert user_collection.documents[0]['balance'] == 30.0
    assert len(user_collection.documents[0]['credit_receipts']) == 1
    assert len(transaction_collection.documents) == 1


@pytest.mark.asyncio
async def test_archived_card_replay_preserves_complete_payment_record(monkeypatch):
    payment_id = 'SW42_N003'
    archived = {
        'user_id': 42, 'amount_rub': 100.0, 'amount_original': 100.0,
        'currency': 'RUB', 'payment_purpose': 'balance_recharge',
        'status': 'successful', 'telegram_payment_charge_id': 'charge-original',
        'input_currency': 'USD', 'conversion_rate': '100',
        'status_update_date': '01-01-2026 00:00:00',
    }
    admin_collection = MemoryCollection([{
        'payments_queue': True, 'payments': {},
        'successful_payments': {payment_id: deepcopy(archived)},
    }])
    bind_database(monkeypatch, admin_collection, MemoryCollection(), MemoryCollection())
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_card.payment_status, 'get', AsyncMock(return_value='successful'))
    monkeypatch.setattr(from_card.navigation, 'return_to_menu', AsyncMock())
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        data=from_card.template + payment_id,
        answer=AsyncMock(),
        message=SimpleNamespace(
            answer=AsyncMock(return_value=SimpleNamespace(message_id=3)),
            delete=AsyncMock(), chat=SimpleNamespace(id=42),
        ),
    )

    await from_card.check_card_payment(query, AsyncMock())

    assert admin_collection.documents[0]['successful_payments'][payment_id] == archived
    assert payment_id not in admin_collection.documents[0].get('payments', {})


@pytest.mark.asyncio
async def test_siteapi_foreign_callback_never_reaches_provider(monkeypatch):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    provider = AsyncMock(return_value='successful')
    monkeypatch.setattr(from_card.payment_status, 'get', provider)
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=99), data=from_card.template + payment_id,
        answer=AsyncMock(), message=SimpleNamespace(
            answer=AsyncMock(), delete=AsyncMock(), chat=SimpleNamespace(id=99),
        ),
    )

    await from_card.check_card_payment(query, AsyncMock())

    provider.assert_not_awaited()
    assert user_collection.documents[0]['balance'] == 25.0
    assert transaction_collection.documents == []


@pytest.mark.asyncio
async def test_concurrent_siteapi_success_callbacks_keep_one_credit_and_archive(monkeypatch):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_card.payment_status, 'get', AsyncMock(return_value='successful'))
    monkeypatch.setattr(from_card.navigation, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(10.0, 'RUB')))
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())

    async def callback():
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            data=from_card.template + payment_id,
            answer=AsyncMock(),
            message=SimpleNamespace(
                answer=AsyncMock(return_value=SimpleNamespace(message_id=3)),
                delete=AsyncMock(), chat=SimpleNamespace(id=42),
            ),
        )
        await from_card.check_card_payment(query, AsyncMock())

    await asyncio.gather(callback(), callback())

    assert user_collection.documents[0]['balance'] == 125.0
    assert user_collection.documents[1]['balance'] == 20.0
    assert len(transaction_collection.documents) == 2
    archived = admin_collection.documents[0]['successful_payments'][payment_id]
    assert archived['status'] == 'successful'
    assert archived['settlement'] == {'inviter_id': 7, 'referral_amount_rub': 10.0}
    assert payment_id not in admin_collection.documents[0].get('payments', {})


@pytest.mark.asyncio
async def test_siteapi_retry_after_credit_before_status_repairs_archive(monkeypatch):
    payment_id, admin_collection, user_collection, transaction_collection = payment_database()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_card.payment_status, 'get', AsyncMock(return_value='successful'))
    monkeypatch.setattr(from_card.navigation, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(10.0, 'RUB')))
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    update_status = from_card.admin.update_payment_status
    first_attempt = True

    async def fail_once(*args, **kwargs):
        nonlocal first_attempt
        if first_attempt:
            first_attempt = False
            raise SimulatedCrash('after payment and referral ledger, before status')
        return await update_status(*args, **kwargs)

    monkeypatch.setattr(from_card.admin, 'update_payment_status', fail_once)

    async def callback():
        query = SimpleNamespace(
            from_user=SimpleNamespace(id=42), data=from_card.template + payment_id,
            answer=AsyncMock(), message=SimpleNamespace(
                answer=AsyncMock(return_value=SimpleNamespace(message_id=3)),
                delete=AsyncMock(), chat=SimpleNamespace(id=42),
            ),
        )
        await from_card.check_card_payment(query, AsyncMock())

    with pytest.raises(SimulatedCrash, match='before status'):
        await callback()
    assert user_collection.documents[0]['balance'] == 125.0
    assert len(transaction_collection.documents) == 2
    assert 'status' not in admin_collection.documents[0]['payments'][payment_id] or \
        admin_collection.documents[0]['payments'][payment_id]['status'] is None

    await callback()

    assert user_collection.documents[0]['balance'] == 125.0
    assert user_collection.documents[1]['balance'] == 20.0
    assert len(transaction_collection.documents) == 2
    assert admin_collection.documents[0]['successful_payments'][payment_id]['status'] == 'successful'


@pytest.mark.asyncio
async def test_manual_operation_id_is_bound_to_user_and_amount(monkeypatch):
    admin_collection, user_collection, transaction_collection = (
        MemoryCollection(), MemoryCollection([{'id': 42, 'balance': 0}, {'id': 43, 'balance': 0}]),
        MemoryCollection(),
    )
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    args = {'admin_id': 1, 'target_user': {'id': 42}, 'amount': 25.0, 'operation_id': 'stable-op'}

    await balance_recharge.apply_manual_deposit(**args)
    with pytest.raises(ValueError, match='operation|amount|user|mismatch'):
        await balance_recharge.apply_manual_deposit(**{**args, 'target_user': {'id': 43}})
    with pytest.raises(ValueError, match='operation|amount|user|mismatch'):
        await balance_recharge.apply_manual_deposit(**{**args, 'amount': 26.0})

    assert [doc['balance'] for doc in user_collection.documents] == [25.0, 0]
    assert len(transaction_collection.documents) == 1


@pytest.mark.asyncio
async def test_global_operation_binding_rejects_other_owner_after_credit_before_log(monkeypatch):
    admin_collection, user_collection, transaction_collection = (
        MemoryCollection(), MemoryCollection([{'id': 42, 'balance': 0}, {'id': 43, 'balance': 0}]),
        MemoryCollection(),
    )
    balance_receipt_collection = bind_database(
        monkeypatch, admin_collection, user_collection, transaction_collection,
    )

    # Model a process dying after a balance receipt was persisted but before it
    # could add the corresponding ledger row. The same key cannot bind to another user.
    await users.credit_once(42, 25.0, 'manual:global-owner-op')
    with pytest.raises(ValueError, match='owner or amount mismatch'):
        await balance_recharge.apply_manual_deposit(
            admin_id=1, target_user={'id': 43}, amount=25.0, operation_id='global-owner-op',
        )

    assert user_collection.documents[0]['balance'] == 25.0
    assert user_collection.documents[1]['balance'] == 0
    assert len(user_collection.documents[0]['credit_receipts']) == 1
    assert transaction_collection.documents == []
    assert len(balance_receipt_collection.documents) == 1


@pytest.mark.asyncio
async def test_stars_precheckout_rejects_foreign_old_and_mismatched_invoices(monkeypatch):
    payment_id = 'S42_N007'
    get_payment = AsyncMock(return_value={
        'user_id': 42, 'currency': 'XTR', 'amount_original': 777,
        'status': 'successful',
    })
    answer = AsyncMock()
    monkeypatch.setattr(from_telegram_stars.admin, 'get_payment_info', get_payment)
    monkeypatch.setattr(from_telegram_stars.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_telegram_stars.bot, 'answer_pre_checkout_query', answer)

    for owner, currency, amount in ((99, 'XTR', 777), (42, 'RUB', 777), (42, 'XTR', 778),
                                    (42, 'XTR', 777)):
        event = SimpleNamespace(
            id=f'checkout-{owner}-{currency}-{amount}',
            from_user=SimpleNamespace(id=owner), currency=currency, total_amount=amount,
            invoice_payload=from_telegram_stars.template + payment_id,
        )
        await from_telegram_stars.pre_checkout_query_handler(event)

    assert answer.await_count == 4
    assert all(call.kwargs['ok'] is False for call in answer.await_args_list)


@pytest.mark.asyncio
async def test_stars_precheckout_atomically_reserves_invoice_for_one_query_id(monkeypatch):
    payment_id = 'S42_N008'
    admin_collection = MemoryCollection([{
        'payments_queue': True,
        'payments': {payment_id: {
            'user_id': 42, 'currency': 'XTR', 'amount_original': 777, 'amount_rub': 500.0, 'status': None,
        }},
        'successful_payments': {},
    }])
    bind_database(monkeypatch, admin_collection, MemoryCollection([{'id': 42}]), MemoryCollection())
    monkeypatch.setattr(from_telegram_stars.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_telegram_stars, 'convert_to_stars', AsyncMock(return_value=777))

    answer_rows = []
    both_answers_ready = asyncio.Event()

    async def answer_pre_checkout(query_id, *, ok, error_message):
        answer_rows.append((query_id, ok, error_message))
        if len(answer_rows) == 2:
            both_answers_ready.set()
        if len(answer_rows) <= 2:
            await both_answers_ready.wait()

    monkeypatch.setattr(from_telegram_stars.bot, 'answer_pre_checkout_query', answer_pre_checkout)

    def make_query(query_id):
        return SimpleNamespace(
            id=query_id, from_user=SimpleNamespace(id=42), currency='XTR', total_amount=777,
            invoice_payload=from_telegram_stars.template + payment_id,
        )

    queries = [make_query('precheckout-A'), make_query('precheckout-B')]
    await asyncio.gather(*(from_telegram_stars.pre_checkout_query_handler(query) for query in queries))

    accepted_queries = {query_id for query_id, ok, _ in answer_rows if ok}
    assert len(accepted_queries) == 1

    accepted_query = next(query for query in queries if query.id in accepted_queries)
    await from_telegram_stars.pre_checkout_query_handler(accepted_query)
    assert answer_rows[-1] == (accepted_query.id, True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,currency,amount', [(99, 'XTR', 777), (42, 'USD', 777), (42, 'XTR', 778)])
async def test_stars_success_rejects_foreign_currency_and_amount(monkeypatch, owner, currency, amount):
    payment_id = 'S42_N009'
    admin_collection = MemoryCollection([
        {'payments_queue': True, 'payments': {payment_id: {
            'user_id': 42, 'currency': 'XTR', 'amount_original': 777,
            'amount_rub': 900.0, 'payment_url': 123, 'status': None,
        }}, 'successful_payments': {}},
        {'shop_settings': True, 'referral_deposit_reward_percent': 0},
    ])
    user_collection = MemoryCollection([{'id': 42, 'balance': 0, 'lang': 'en'}])
    transaction_collection = MemoryCollection()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    event = SimpleNamespace(
        from_user=SimpleNamespace(id=owner),
        successful_payment=SimpleNamespace(
            invoice_payload=from_telegram_stars.template + payment_id,
            currency=currency, total_amount=amount,
            telegram_payment_charge_id='valid-charge-for-other-event',
        ),
        answer=AsyncMock(),
    )

    await from_telegram_stars.successful_payment_handler(event, AsyncMock())

    assert user_collection.documents[0]['balance'] == 0
    assert transaction_collection.documents == []


@pytest.mark.asyncio
async def test_stars_charge_id_cannot_be_reused_for_another_invoice(monkeypatch):
    payment_ids = ('S42_N004', 'S42_N005')
    admin_collection = MemoryCollection([
        {'payments_queue': True, 'payments': {
            payment_id: {
                'user_id': 42, 'currency': 'XTR', 'amount_original': 777,
                'amount_rub': 900.0, 'payment_url': 123, 'status': None,
            } for payment_id in payment_ids
        }, 'successful_payments': {}},
        {'shop_settings': True, 'referral_deposit_reward_percent': 0},
    ])
    user_collection = MemoryCollection([{'id': 42, 'balance': 0, 'lang': 'en'}])
    transaction_collection = MemoryCollection()
    charge_collection = MemoryCollection()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection, charge_collection)
    monkeypatch.setattr(from_telegram_stars, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(from_telegram_stars.bot, 'delete_message', AsyncMock())

    async def replay(payment_id):
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            successful_payment=SimpleNamespace(
                invoice_payload=from_telegram_stars.template + payment_id,
                currency='XTR', total_amount=777,
                telegram_payment_charge_id='same-real-charge',
            ),
            answer=AsyncMock(),
        )
        await from_telegram_stars.successful_payment_handler(message, AsyncMock())

    await replay('S42_N004')
    await replay('S42_N005')

    assert user_collection.documents[0]['balance'] == 900.0
    assert len(user_collection.documents[0]['credit_receipts']) == 1
    assert len(transaction_collection.documents) == 1
    assert len(charge_collection.documents) == 1


@pytest.mark.asyncio
async def test_stars_success_requires_nonempty_charge_id(monkeypatch):
    admin_collection = MemoryCollection([
        {'payments_queue': True, 'payments': {'S42_N006': {
            'user_id': 42, 'currency': 'XTR', 'amount_original': 777,
            'amount_rub': 900.0, 'payment_url': 123, 'status': None,
        }}, 'successful_payments': {}},
        {'shop_settings': True, 'referral_deposit_reward_percent': 0},
    ])
    user_collection = MemoryCollection([{'id': 42, 'balance': 0, 'lang': 'en'}])
    transaction_collection = MemoryCollection()
    bind_database(monkeypatch, admin_collection, user_collection, transaction_collection)
    monkeypatch.setattr(from_telegram_stars, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(from_telegram_stars.bot, 'delete_message', AsyncMock())
    event = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        successful_payment=SimpleNamespace(
            invoice_payload=from_telegram_stars.template + 'S42_N006',
            currency='XTR', total_amount=777, telegram_payment_charge_id='',
        ),
        answer=AsyncMock(),
    )

    await from_telegram_stars.successful_payment_handler(event, AsyncMock())

    assert user_collection.documents[0]['balance'] == 0
    assert transaction_collection.documents == []
