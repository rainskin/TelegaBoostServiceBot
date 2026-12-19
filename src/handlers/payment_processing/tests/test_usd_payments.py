import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

import loader
from busines_logic import balance_recharge
from core.db import users
from core.db.admin import Admin
from core.db.models.order_item import OrderItem
from core.localisation.texts import messages
from enums.orders.order_status import OrderStatus
from handlers.payment_processing import from_balance, from_card, from_telegram_stars
from utils.currencies import usd


def callback(data='payment_method_card', user_id=42):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id), data=data, answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=100, answer=AsyncMock(), delete=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_usd_card_invoice_keeps_rub_contract_and_quote(monkeypatch):
    quote = usd.build_recharge_quote(10, 'USD', 98, 5)
    data = {**quote, 'payment_purpose': 'balance_recharge', 'payment_message_id': 100, 'quote_token': 'quote'}
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_card.storage, 'get_data', AsyncMock(return_value=data))
    monkeypatch.setattr(from_card.storage, 'delete_data', AsyncMock())
    monkeypatch.setattr(from_card, 'get_internal_order_id', AsyncMock(return_value='42_N001'))
    url = AsyncMock(return_value='https://example.test/pay/test/')
    monkeypatch.setattr(from_card.payment_url, 'get', url)
    save = AsyncMock()
    monkeypatch.setattr(from_card.admin, 'save_payment', save)
    query = callback()
    await from_card.create_card_payment(query, AsyncMock())
    url.assert_awaited_once_with(42, 'SW42_N001', 980)
    payment_id, payment = save.call_args.args
    assert payment_id == 'SW42_N001'
    assert payment['currency'] == 'RUB'
    assert payment['amount_rub'] == 931
    assert payment['amount_original'] == 980
    assert usd.quote_fields(payment) == quote
    assert '10.00 USD' in query.message.answer.call_args.args[0]
    assert '980.00 RUB' in query.message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_card_check_rejects_another_users_invoice_before_provider(monkeypatch):
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='ru'))
    monkeypatch.setattr(from_card.admin, 'get_payment_info', AsyncMock(return_value={
        'user_id': 99, 'currency': 'RUB', 'amount_rub': 980,
    }))
    provider = AsyncMock()
    monkeypatch.setattr(from_card.payment_status, 'get', provider)
    await from_card.check_card_payment(callback(from_card.template + 'SW42_N001'), AsyncMock())
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_usd_stars_invoice_uses_rub_calculation_and_xtr(monkeypatch):
    quote = usd.build_recharge_quote(10, 'USD', 98, 5)
    monkeypatch.setattr(from_telegram_stars.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_telegram_stars.storage, 'get_data', AsyncMock(return_value={
        **quote, 'payment_purpose': 'balance_recharge', 'payment_message_id': 100, 'quote_token': 'quote',
    }))
    monkeypatch.setattr(from_telegram_stars.storage, 'delete_data', AsyncMock())
    monkeypatch.setattr(from_telegram_stars, 'get_internal_order_id', AsyncMock(return_value='42_N001'))
    convert = AsyncMock(return_value=777)
    monkeypatch.setattr(from_telegram_stars, 'convert_to_stars', convert)
    monkeypatch.setattr(from_telegram_stars, 'send_invoice', AsyncMock(return_value=SimpleNamespace(message_id=123)))
    save = AsyncMock()
    monkeypatch.setattr(from_telegram_stars.admin, 'save_payment', save)
    await from_telegram_stars.handle_payment(callback('payment_method_telegram_stars'), AsyncMock())
    convert.assert_awaited_once_with(980)
    payment = save.call_args.args[1]
    assert payment['currency'] == 'XTR'
    assert payment['amount_original'] == 777
    assert payment['amount_rub'] == 931
    assert usd.quote_fields(payment) == quote


@pytest.mark.asyncio
@pytest.mark.parametrize('owner,currency,amount', [(99, 'XTR', 777), (42, 'USD', 777), (42, 'XTR', 778)])
async def test_stars_rejects_wrong_owner_currency_or_amount(monkeypatch, owner, currency, amount):
    payment = {'user_id': 42, 'currency': 'XTR', 'amount_original': 777,
               'amount_rub': 931, 'payment_url': 123}
    monkeypatch.setattr(from_telegram_stars.admin, 'get_payment_info', AsyncMock(return_value=payment))
    monkeypatch.setattr(from_telegram_stars.users, 'get_user_lang', AsyncMock(return_value='en'))
    apply = AsyncMock()
    monkeypatch.setattr(from_telegram_stars, '_add_balance', apply)
    msg = SimpleNamespace(from_user=SimpleNamespace(id=owner), successful_payment=SimpleNamespace(
        invoice_payload=from_telegram_stars.template + 'S42_N001', currency=currency,
        total_amount=amount, telegram_payment_charge_id='tg-test',
    ))
    await from_telegram_stars.successful_payment_handler(msg, AsyncMock())
    apply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('currency,amount,valid', [('XTR', 777, True), ('USD', 777, False), ('XTR', 778, False)])
async def test_stars_precheckout_validates_exact_invoice(monkeypatch, currency, amount, valid):
    monkeypatch.setattr(from_telegram_stars.admin, 'reserve_stars_checkout', AsyncMock(return_value=True))
    monkeypatch.setattr(from_telegram_stars.admin, 'get_payment_info', AsyncMock(return_value={
        'user_id': 42, 'currency': 'XTR', 'amount_original': 777, 'amount_rub': 500.0,
    }))
    monkeypatch.setattr(from_telegram_stars, 'convert_to_stars', AsyncMock(return_value=777))
    monkeypatch.setattr(from_telegram_stars.users, 'get_user_lang', AsyncMock(return_value='ru'))
    answer = AsyncMock()
    monkeypatch.setattr(from_telegram_stars.bot, 'answer_pre_checkout_query', answer)
    event = SimpleNamespace(id='checkout', from_user=SimpleNamespace(id=42), currency=currency,
                            total_amount=amount, invoice_payload=from_telegram_stars.template + 'S42_N001')
    await from_telegram_stars.pre_checkout_query_handler(event)
    assert answer.call_args.kwargs['ok'] is valid
    if not valid:
        assert 'Счёт' in answer.call_args.kwargs['error_message']


def test_receipt_uses_saved_quote_without_current_rate():
    quote = usd.build_recharge_quote(10, 'USD', 98, 5)
    text = balance_recharge.payment_receipt_text({**quote, 'amount_rub': 931}, 'en')
    assert '9.50 USD' in text and '931.00 RUB' in text and '98 RUB' in text
    assert '105.00 RUB' in balance_recharge.payment_receipt_text({'amount_rub': 105}, 'en')


@pytest.mark.parametrize('lang', ['ru', 'en'])
def test_rub_recharge_has_no_exchange_rate_or_duplicate_amounts(lang):
    quote = usd.build_recharge_quote(1000, 'RUB', None, 5)
    assert quote['invoice_amount_rub'] == 1000
    assert quote['credited_amount_rub'] == quote['credited_amount_display'] == 950
    text = balance_recharge.payment_receipt_text({**quote, 'amount_rub': 950}, lang)
    assert '1000.00 RUB' in text and '950.00 RUB' in text
    for rendered in (text, messages.get_manual_deposit_quote_text(lang, quote)):
        assert 'Курс:' not in rendered and 'Rate:' not in rendered
        assert '(1000.00 RUB)' not in rendered and '(950.00 RUB)' not in rendered


@pytest.mark.parametrize('lang,label', [('ru', 'Курс'), ('en', 'Rate')])
def test_usd_quote_separates_exchange_rate_with_blank_line(lang, label):
    quote = usd.build_recharge_quote(10, 'USD', '80.78', 0)
    text = messages.get_recharge_quote_text(lang, quote)
    assert '10.00 USD' in text and '(807.80 RUB)' in text
    assert f'\n\n{label}: 1 USD = 80.78 RUB' in text


@pytest.mark.asyncio
@pytest.mark.parametrize('price,cost', [(0, 1), (10, 11), (10, -1)])
async def test_unfunded_or_loss_making_order_is_rejected_before_claim(monkeypatch, price, cost):
    item = SimpleNamespace(user_id=42, internal_order_id='42_N0017test', deleted=False,
                           order_status=OrderStatus.UNPAID, total_amount=price,
                           amount_without_commission=cost)
    monkeypatch.setattr(from_balance.orders_queue, 'get', AsyncMock(return_value=item))
    claim = AsyncMock()
    debit = AsyncMock()
    monkeypatch.setattr(from_balance.orders_queue, 'claim_payment', claim)
    monkeypatch.setattr(from_balance.users, 'debit_once', debit)
    with pytest.raises(ValueError, match='recorded cost'):
        await from_balance.pay_order(42, cast(OrderItem, item))
    claim.assert_not_awaited()
    debit.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_continues_after_one_failed_cancellation(monkeypatch):
    from busines_logic.order_managment import place_paid_orders_to_que
    from handlers.callback_handlers import cancel_order

    items = [SimpleNamespace(user_id=42, internal_order_id='bad'),
             SimpleNamespace(user_id=43, internal_order_id='good')]
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_pending_cancellations',
                        AsyncMock(return_value=items))
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_awaiting_payments', AsyncMock(return_value=[]))
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_paid_orders', AsyncMock(return_value=[]))
    cancel = AsyncMock(side_effect=[ValueError('Invalid legacy record'), (True, 20)])
    monkeypatch.setattr(cancel_order, 'cancel_not_accepted_order_by_internal_order_id', cancel)
    await place_paid_orders_to_que.try_place_paid_orders()
    assert cancel.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_payment_recovery_never_charges_unfunded_draft_after_future_topup(monkeypatch, committed):
    from busines_logic.order_managment import place_paid_orders_to_que

    item = SimpleNamespace(user_id=42, internal_order_id='42_N0017draft', payment_attempt=None)
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_pending_cancellations',
                        AsyncMock(return_value=[]))
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_awaiting_payments',
                        AsyncMock(return_value=[item]))
    monkeypatch.setattr(place_paid_orders_to_que.orders_queue, 'get_paid_orders', AsyncMock(return_value=[]))
    monkeypatch.setattr(place_paid_orders_to_que.users, 'get_debit_receipt',
                        AsyncMock(return_value={'amount': 20, 'balance_after': 80} if committed else None))
    pay = AsyncMock()
    monkeypatch.setattr(from_balance, 'pay_order', pay)
    await place_paid_orders_to_que.try_place_paid_orders()
    assert pay.await_count == int(committed)


@pytest.mark.asyncio
async def test_duplicate_and_crash_recovery_credit_and_referral_once(monkeypatch):
    payment = {'user_id': 42, 'amount_rub': 931, 'currency': 'RUB', 'status': None}
    monkeypatch.setattr(balance_recharge.admin, 'get_payment_info', AsyncMock(return_value=payment))
    monkeypatch.setattr(users, 'get_inviter_id', AsyncMock(return_value=7))
    monkeypatch.setattr(users, 'is_registered', AsyncMock(return_value=True))
    monkeypatch.setattr(balance_recharge.admin, 'get_referral_deposit_reward', AsyncMock(return_value=10))

    async def prepare(payment_id, settlement):
        return payment.setdefault('settlement', settlement)

    monkeypatch.setattr(balance_recharge.admin, 'prepare_payment_settlement', prepare)
    balances, receipts, transaction_log = {42: 0.0, 7: 0.0}, {}, {}

    async def credit(user_id, amount, operation_id, referral=False):
        if operation_id not in receipts:
            balances[user_id] += amount
            receipts[operation_id] = {'balance_after': balances[user_id], 'amount': amount}
        await asyncio.sleep(0)
        return receipts[operation_id]

    crash = True

    async def save(item, operation_id):
        nonlocal crash
        if crash:
            crash = False
            raise RuntimeError('Simulated crash after durable balance update')
        inserted = operation_id not in transaction_log
        transaction_log.setdefault(operation_id, item)
        return inserted

    monkeypatch.setattr(users, 'credit_once', credit)
    monkeypatch.setattr(balance_recharge.transactions, 'save_credit_once', save)
    monkeypatch.setattr(usd, 'notification_amount', AsyncMock(return_value=(0.95, 'USD')))
    monkeypatch.setattr(users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())
    with pytest.raises(RuntimeError, match='Simulated crash'):
        await balance_recharge.apply_payment_credit(42, 931, 'SW42_N001')
    await asyncio.gather(*(balance_recharge.apply_payment_credit(42, 931, 'SW42_N001') for _ in range(3)))
    assert balances == {42: 931, 7: 93.1}
    assert len(transaction_log) == 2
    assert transaction_log['payment:SW42_N001'].balance_after == 931
    assert transaction_log['referral:SW42_N001'].amount == -93.1


@pytest.mark.asyncio
async def test_completed_legacy_payment_needs_no_rate_or_credit(monkeypatch):
    monkeypatch.setattr(balance_recharge.admin, 'get_payment_info', AsyncMock(return_value={
        'user_id': 42, 'amount_rub': 100, 'status': 'successful',
    }))
    credit = AsyncMock()
    monkeypatch.setattr(users, 'credit_once', credit)
    await balance_recharge.apply_payment_credit(42, 100, 'S42_N001')
    credit.assert_not_awaited()


@pytest.mark.asyncio
async def test_db_currency_defaults_and_atomic_receipt_query(monkeypatch):
    collection = SimpleNamespace(find_one=AsyncMock(return_value={'id': 42}),
                                 update_one=AsyncMock(), find_one_and_update=AsyncMock())
    monkeypatch.setattr(loader, 'db_users', collection)
    monkeypatch.setattr(users, '_bind_balance_operation', AsyncMock())
    assert await users.get_user_currency(42) == 'RUB'
    await users.switch_currency(42, 'USD')
    collection.update_one.assert_awaited_once_with({'id': 42}, {'$set': {'currency': 'USD'}})
    with pytest.raises(ValueError):
        await users.switch_currency(42, 'EUR')
    # Simulate a retry after the first atomic Mongo update already committed.
    import hashlib
    key = hashlib.sha256(b'payment:test').hexdigest()
    existing = {'credit_receipts': {key: {'amount': 10, 'balance_after': 110}}}
    collection.find_one_and_update.return_value = None
    collection.find_one.return_value = existing
    receipt = await users.credit_once(42, 10, 'payment:test')
    assert receipt['balance_after'] == 110
    query, pipeline = collection.find_one_and_update.call_args.args
    assert query[f'credit_receipts.{key}'] == {'$exists': False}
    assert pipeline[1]['$set'][f'credit_receipts.{key}']['balance_after'] == '$balance'


@pytest.mark.asyncio
async def test_admin_defaults_are_added_only_when_missing(monkeypatch):
    collection = SimpleNamespace(update_one=AsyncMock(), create_index=AsyncMock())
    monkeypatch.setattr(loader, 'db', {'admin': collection})
    await Admin().init()
    collection.create_index.assert_awaited_once_with('payments_queue', unique=True,
                                                   partialFilterExpression={'payments_queue': True})
    collection.update_one.assert_any_await(
        {'payments_queue': True},
        {'$setOnInsert': {'payments': {}, 'successful_payments': {}, 'failed_payments': {}}},
        upsert=True,
    )
    updates = collection.update_one.call_args_list
    for field in ('usd_rate_margin_rub', 'usd_to_rub_rate_override'):
        matches = [call for call in updates if call.args[0].get(field) == {'$exists': False}]
        assert len(matches) == 1
        assert matches[0].args[0]['exchange_rates'] is True
