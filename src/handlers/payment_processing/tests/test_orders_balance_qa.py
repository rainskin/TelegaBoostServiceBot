"""Adversarial, network-free checks for RUB order funding and refunds."""

import asyncio
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest

import loader
from busines_logic.order_managment import (
    handle_canceled_orders,
    place_paid_orders_to_que,
    take_into_work,
)
from busines_logic.process_orders import standard_order, tg_stars_order
from core.db import users as users_db
from core.db.models.order_item import OrderItem
from core.db.models.transaction_item import TransactionItem
from core.db.transactions import transactions as transactions_db
from enums.orders.order_status import OrderStatus
from enums.orders.service_type import ServiceType
from enums.transaction_type import TransactionType
from handlers.callback_handlers import cancel_order
from handlers.payment_processing import from_balance
from handlers.unpaid_orders import pay_order as unpaid_pay
from handlers.unpaid_orders.delete_order import delete_unpaid_order
from handlers.payment_processing.tests.mongo_model import MemoryCollection


def model_data(item):
    return item.model_dump() if hasattr(item, 'model_dump') else item.dict()


def order(order_id='42_N001', user_id=42, amount: float = 20, status=OrderStatus.UNPAID,
          deleted=False, quantity=1, service_type=ServiceType.STANDARD):
    return OrderItem(
        internal_order_id=order_id,
        user_id=user_id,
        service_type=service_type,
        url='https://example.test/target',
        quantity=quantity,
        amount_without_commission=amount,
        total_amount=amount,
        profit=0,
        service_id=1,
        provider_service_type='subscriptions' if quantity > 1 else None,
        subscription_posts=3 if quantity > 1 else None,
        subscription_min=1 if quantity > 1 else None,
        subscription_max=5 if quantity > 1 else None,
        order_status=status,
        deleted=deleted,
    )


def assert_conservation(opening, deposits, refunds, debits, closing):
    expected = round(opening + deposits + refunds - debits, 2)
    assert round(closing, 2) == expected
    assert closing >= 0


class PaymentState:
    def __init__(self, balance, orders=()):
        self.users = MemoryCollection([{'id': 42, 'balance': balance}])
        self.orders = MemoryCollection([model_data(item) for item in orders])
        self.order_records = MemoryCollection()
        self.admin = MemoryCollection()
        self.balance_operations = MemoryCollection()
        self.transactions_collection = MemoryCollection()

    @property
    def balance(self):
        return self.users.documents[0]['balance']

    @property
    def transactions(self):
        return [TransactionItem(**document) for document in self.transactions_collection.documents]


def install_payment_state(monkeypatch, state):
    monkeypatch.setattr(loader, 'db_users', state.users)
    monkeypatch.setattr(loader, 'db_orders', state.order_records)
    monkeypatch.setattr(loader, 'db', {
        'main_orders_queue': state.orders,
        'admin': state.admin,
        'balance_operation_receipts': state.balance_operations,
    })
    monkeypatch.setattr(loader, 'motor_client', {'isolated_tests': {'transactions': state.transactions_collection}})


async def payment_oracle_setup(monkeypatch, balance, order_items):
    state = PaymentState(balance, order_items)
    install_payment_state(monkeypatch, state)
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value={
        'service': 1, 'type': 'Default', 'rate': 1, 'min': 1, 'max': 1000000,
    }))
    monkeypatch.setattr(tg_stars_order.usdt, 'to_rub_rate', AsyncMock(return_value=100))
    return state


@pytest.mark.asyncio
async def test_replaying_same_balance_payment_debits_and_ledgers_once(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])

    await from_balance.pay_order(42, paid_order)
    await from_balance.pay_order(42, paid_order)

    payment_rows = [item for item in state.transactions
                    if item.transaction_type == TransactionType.PAYMENT]
    assert state.balance == 80
    assert len(payment_rows) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.PAID.value
    assert len(state.users.documents[0].get('debit_receipts', {})) == 1
    assert_conservation(100, 0, 0, sum(-item.amount for item in payment_rows), state.balance)


@pytest.mark.asyncio
async def test_parallel_orders_for_one_user_preserve_balance_and_ledger(monkeypatch):
    orders = [order('42_N001', amount=60), order('42_N002', amount=60)]
    state = await payment_oracle_setup(monkeypatch, 100, orders)
    state.orders.operation_barrier = asyncio.Barrier(2)
    state.users.operation_barrier = asyncio.Barrier(2)

    await asyncio.gather(*(from_balance.pay_order(42, item) for item in orders))

    payment_rows = [item for item in state.transactions
                    if item.transaction_type == TransactionType.PAYMENT]
    debits = sum(-item.amount for item in payment_rows)
    assert state.balance >= 0
    assert_conservation(100, 0, 0, debits, state.balance)
    assert len(payment_rows) <= 1
    paid_orders = [item for item in state.orders.documents
                   if item['order_status'] == OrderStatus.PAID.value]
    debit_receipts = state.users.documents[0].get('debit_receipts', {})
    assert len(paid_orders) == len(debit_receipts) == len(payment_rows) == 1


@pytest.mark.asyncio
async def test_parallel_replay_of_one_order_debits_once(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    state.orders.operation_barrier = asyncio.Barrier(2)
    state.users.operation_barrier = asyncio.Barrier(2)

    await asyncio.gather(from_balance.pay_order(42, paid_order),
                         from_balance.pay_order(42, order(amount=20)))

    payment_rows = [item for item in state.transactions
                    if item.transaction_type == TransactionType.PAYMENT]
    assert state.balance == 80
    assert len(payment_rows) == 1
    assert len(state.orders.documents) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.PAID.value
    assert len(state.users.documents[0].get('debit_receipts', {})) == 1


@pytest.mark.asyncio
async def test_parallel_topup_and_debit_apply_both_atomic_balance_changes(monkeypatch):
    paid_order = order(amount=60)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    state.users.operation_barrier = asyncio.Barrier(2)

    async def top_up():
        receipt = await users_db.credit_once(42, 50, 'payment:topup-1')
        await transactions_db.save_credit_once(TransactionItem(
            user_id=42, transaction_type=TransactionType.DEPOSIT,
            amount=50, balance_after=receipt['balance_after'], meta={},
        ), 'payment:topup-1')

    await asyncio.gather(top_up(), from_balance.pay_order(42, paid_order))

    rows = state.transactions
    deposits = sum(item.amount for item in rows if item.transaction_type == TransactionType.DEPOSIT)
    debits = sum(-item.amount for item in rows if item.transaction_type == TransactionType.PAYMENT)
    assert_conservation(100, deposits, 0, debits, state.balance)
    assert (deposits, debits, state.balance) == (50, 60, 90)


def balance_payment_handler():
    callbacks = [handler.callback for handler in from_balance.dp.callback_query.handlers
                 if handler.callback.__module__ == from_balance.__name__]
    return min(callbacks, key=lambda callback: callback.__code__.co_firstlineno)


async def invoke_balance_payment(monkeypatch, order_item, user_id=42, balance=100):
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=user_id),
        data='payment_method_internal_balance',
        answer=AsyncMock(),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=user_id), message_id=100, answer=AsyncMock(), delete=AsyncMock()
        ),
    )
    monkeypatch.setattr(from_balance.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_balance.storage, 'get_data', AsyncMock(return_value={
        'internal_order_id': order_item.internal_order_id,
        'payment_purpose': 'order', 'payment_message_id': 100,
        'message_with_order_info_id': None,
    }))
    monkeypatch.setattr(from_balance.orders_queue, 'get', AsyncMock(return_value=order_item))
    monkeypatch.setattr(from_balance.users, 'get_balance', AsyncMock(return_value=balance))
    monkeypatch.setattr(from_balance.usd, 'display_context', AsyncMock(return_value=('RUB', 1)))
    pay = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(from_balance, 'pay_order', pay)
    monkeypatch.setattr(from_balance, 'place_paid_order', enqueue)
    monkeypatch.setattr(from_balance.navigation, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(from_balance.storage, 'delete_data', AsyncMock())
    await balance_payment_handler()(query, AsyncMock())
    return query, pay, enqueue


@pytest.mark.asyncio
@pytest.mark.parametrize('balance,should_pay', [(19.99, False), (20, True)])
async def test_balance_payment_boundary_requires_exact_rub_funding(monkeypatch, balance, should_pay):
    _, pay, enqueue = await invoke_balance_payment(monkeypatch, order(amount=20), balance=balance)
    assert pay.await_count == int(should_pay)
    assert enqueue.await_count == int(should_pay)


@pytest.mark.asyncio
async def test_balance_payment_rejects_foreign_order_owner(monkeypatch):
    _, pay, enqueue = await invoke_balance_payment(
        monkeypatch, order('99_N001', user_id=99, amount=10), user_id=42
    )
    pay.assert_not_awaited()
    enqueue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [OrderStatus.PENDING, OrderStatus.CANCELED, OrderStatus.COMPLETED])
async def test_pay_order_does_not_debit_terminal_or_active_order(monkeypatch, status):
    pending_order = order(status=status, amount=10)
    state = await payment_oracle_setup(monkeypatch, 100, [pending_order])

    try:
        result = await from_balance.pay_order(42, pending_order)
    except ValueError:
        result = False

    assert not result
    assert state.balance == 100
    assert state.transactions == []


@pytest.mark.asyncio
async def test_exact_balance_funds_one_order_and_insufficient_balance_funds_none(monkeypatch):
    exact = order('42_exact', amount=100)
    exact_state = await payment_oracle_setup(monkeypatch, 100, [exact])
    assert await from_balance.pay_order(42, exact)
    assert exact_state.balance == 0
    assert len(exact_state.transactions) == 1
    assert exact_state.transactions[0].amount == -100

    too_expensive = order('42_short', amount=100.01)
    short_state = await payment_oracle_setup(monkeypatch, 100, [too_expensive])
    assert not await from_balance.pay_order(42, too_expensive)
    assert short_state.balance == 100
    assert short_state.transactions == []
    assert short_state.orders.documents[0]['order_status'] == OrderStatus.UNPAID.value
    assert not short_state.orders.documents[0]['payment_started']


@pytest.mark.asyncio
async def test_rejected_payment_attempt_cannot_debit_after_delete_and_topup(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 10, [draft])
    debit = users_db.debit_once
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def delayed_debit(*args):
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await debit(*args)

    monkeypatch.setattr(users_db, 'debit_once', delayed_debit)
    stale = asyncio.create_task(from_balance.pay_order(42, order(amount=20)))
    await entered.wait()
    assert not await from_balance.pay_order(42, draft)
    assert await delete_unpaid_order(42, draft.internal_order_id)
    await users_db.credit_once(42, 100, 'topup-after-delete')
    resume.set()
    assert not await stale

    assert state.balance == 110
    assert state.transactions == []
    assert state.orders.documents[0]['deleted'] is True
    assert not state.users.documents[0].get('debit_receipts')


@pytest.mark.asyncio
async def test_failed_debit_rollback_recovery_then_explicit_retry(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 10, [draft])
    rollback = from_balance.orders_queue.rollback_payment
    monkeypatch.setattr(from_balance.orders_queue, 'rollback_payment', AsyncMock(side_effect=RuntimeError('crash')))
    with pytest.raises(RuntimeError, match='crash'):
        await from_balance.pay_order(42, draft)
    assert state.orders.documents[0]['order_status'] == OrderStatus.AWAITING.value
    await users_db.credit_once(42, 100, 'topup-before-recovery')

    monkeypatch.setattr(from_balance.orders_queue, 'rollback_payment', rollback)
    await place_paid_orders_to_que.try_place_paid_orders()
    assert state.balance == 110
    assert state.orders.documents[0]['order_status'] == OrderStatus.UNPAID.value
    assert await from_balance.pay_order(42, draft)
    assert state.balance == 90
    assert len(state.transactions) == 1
    assert not await delete_unpaid_order(42, draft.internal_order_id)


@pytest.mark.asyncio
async def test_claimed_payment_with_committed_debit_cannot_be_deleted(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    state.transactions_collection.fail_next_upsert = True
    with pytest.raises(RuntimeError, match='transaction-log outage'):
        await from_balance.pay_order(42, draft)
    assert not await delete_unpaid_order(42, draft.internal_order_id)
    assert state.balance == 80
    assert await from_balance.pay_order(42, draft)
    assert state.balance == 80
    assert not state.orders.documents[0]['deleted']


@pytest.mark.asyncio
async def test_pay_order_rejects_deleted_or_foreign_order(monkeypatch):
    for item, caller in ((order(deleted=True), 42), (order('99_N001', user_id=99), 42)):
        state = await payment_oracle_setup(monkeypatch, 100, [item])
        with pytest.raises(ValueError):
            await from_balance.pay_order(caller, item)
        assert state.balance == 100
        assert state.transactions == []


@pytest.mark.asyncio
async def test_debit_retry_repairs_transaction_and_order_status_after_crash(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    state.transactions_collection.fail_next_upsert = True

    with pytest.raises(RuntimeError, match='transaction-log outage'):
        await from_balance.pay_order(42, paid_order)

    assert state.balance == 80
    assert state.transactions == []
    assert state.orders.documents[0]['order_status'] == OrderStatus.AWAITING.value

    await from_balance.pay_order(42, paid_order)

    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.PAID.value
    assert_conservation(100, 0, 0, 20, state.balance)


@pytest.mark.asyncio
async def test_status_commit_ack_loss_does_not_repeat_debit_or_ledger(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    complete = from_balance.orders_queue.complete_payment
    fail_ack = True

    async def commit_then_lose_ack(*args):
        nonlocal fail_ack
        await complete(*args)
        if fail_ack:
            fail_ack = False
            raise RuntimeError('injected lost status acknowledgement')

    monkeypatch.setattr(from_balance.orders_queue, 'complete_payment', commit_then_lose_ack)
    with pytest.raises(RuntimeError, match='lost status acknowledgement'):
        await from_balance.pay_order(42, paid_order)
    monkeypatch.setattr(from_balance.orders_queue, 'complete_payment', complete)

    await from_balance.pay_order(42, paid_order)

    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.PAID.value


@pytest.mark.asyncio
async def test_balance_payment_keeps_rub_debit_independent_of_display_currency(monkeypatch):
    debit_amounts = []
    for currency in ('RUB', 'USD'):
        paid_order = order(f'42_{currency}', amount=25)
        state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
        monkeypatch.setattr(from_balance.users, 'get_user_currency', AsyncMock(return_value=currency))
        await from_balance.pay_order(42, paid_order)
        debit_amounts.append(sum(-item.amount for item in state.transactions))
    assert debit_amounts == [25, 25]


@pytest.mark.asyncio
async def test_paid_order_cannot_be_enqueued_more_than_once(monkeypatch):
    enqueue = AsyncMock()
    monkeypatch.setattr(place_paid_orders_to_que, 'place_order', enqueue)
    paid_order = order(status=OrderStatus.PAID)
    await payment_oracle_setup(monkeypatch, 100, [paid_order])

    await place_paid_orders_to_que.place_paid_order(paid_order)
    await place_paid_orders_to_que.place_paid_order(paid_order)

    assert enqueue.await_count == 1


@pytest.mark.asyncio
async def test_enqueue_retry_after_durable_write_upserts_same_order_id(monkeypatch):
    paid_order = order(status=OrderStatus.PAID)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    queued = {}
    attempts = 0

    async def persist_then_crash(item):
        nonlocal attempts
        attempts += 1
        queued[item.internal_order_id] = model_data(item)
        if attempts == 1:
            raise RuntimeError('injected crash after durable queue write')

    monkeypatch.setattr(place_paid_orders_to_que, 'place_order', persist_then_crash)
    with pytest.raises(RuntimeError, match='durable queue write'):
        await place_paid_orders_to_que.place_paid_order(paid_order)

    await place_paid_orders_to_que.place_paid_order(paid_order)

    assert attempts == 2
    assert len(queued) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.PENDING.value


@pytest.mark.asyncio
async def test_unpaid_order_cannot_enter_paid_order_queue(monkeypatch):
    enqueue = AsyncMock()
    monkeypatch.setattr(place_paid_orders_to_que, 'place_order', enqueue)
    unpaid_order = order(status=OrderStatus.UNPAID)
    await payment_oracle_setup(monkeypatch, 100, [unpaid_order])

    await place_paid_orders_to_que.place_paid_order(unpaid_order)

    assert enqueue.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_publication', [False, True])
async def test_published_order_can_be_refunded_after_definite_provider_rejection(monkeypatch, legacy_publication):
    from utils import api

    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    if legacy_publication:
        # Previous code could write the admin execution queue and crash before
        # creating the user's not_accepted_orders refund source.
        state.admin.documents.append({'orders_for_execution': True, 'orders': {
            draft.internal_order_id: model_data(draft),
        }})
    else:
        publish = from_balance.orders_queue.publish_for_execution
        monkeypatch.setattr(from_balance.orders_queue, 'publish_for_execution', AsyncMock(side_effect=RuntimeError('crash')))
        with pytest.raises(RuntimeError, match='crash'):
            await place_paid_orders_to_que.place_paid_order(draft)
        assert await take_into_work.try_get_orders_for_execution() is None
        assert draft.internal_order_id in await cancel_order.orders.get_not_accepted_orders(42)
        monkeypatch.setattr(from_balance.orders_queue, 'publish_for_execution', publish)
        await place_paid_orders_to_que.try_place_paid_orders()

    execution = await take_into_work.try_get_orders_for_execution()
    assert draft.internal_order_id in execution
    assert draft.internal_order_id in await cancel_order.orders.get_not_accepted_orders(42)
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    rejection = api.ProviderOrderCreateError(400, 'rejected', 'body', 'https://provider.test/order')
    monkeypatch.setattr(standard_order.api, 'create_new_order', AsyncMock(side_effect=rejection))
    with pytest.raises(api.ProviderOrderCreateError):
        await standard_order.process_standard_order(draft)

    assert await cancel_order.cancel_not_accepted_order_by_internal_order_id(42, draft.internal_order_id) == (True, 20)
    assert state.balance == 100
    assert len(state.transactions) == 2
    assert not await take_into_work.try_get_orders_for_execution()


@pytest.mark.asyncio
async def test_delayed_paid_publication_cannot_resurrect_completed_standard_order(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    place = place_paid_orders_to_que.place_order
    stale_read = asyncio.Event()
    resume = asyncio.Event()

    async def delayed_place(item):
        if not stale_read.is_set():
            stale_read.set()
            await resume.wait()
        await place(item)

    monkeypatch.setattr(place_paid_orders_to_que, 'place_order', delayed_place)
    delayed = asyncio.create_task(place_paid_orders_to_que.place_paid_order(draft))
    await stale_read.wait()
    await place_paid_orders_to_que.place_paid_order(draft)
    assert draft.internal_order_id in await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    create = AsyncMock(return_value='provider-1')
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(standard_order.users, 'get_user_platform', AsyncMock(return_value='tg_bot'))
    assert await standard_order.process_standard_order(draft)
    await handle_canceled_orders.update_statuses(42, {'provider-1': {'status': 'Completed'}})
    await standard_order.orders_db.move_orders_to_archive(42, 'provider-1')
    resume.set()
    await delayed

    assert not await take_into_work.try_get_orders_for_execution()
    assert not await standard_order.orders_db.get_not_accepted_orders(42)
    assert not await standard_order.process_standard_order(draft)
    assert not await standard_order.orders_db.get_current_orders(42)
    assert state.orders.documents[0]['order_status'] == OrderStatus.COMPLETED.value
    archive = await standard_order.orders_db.get_orders_from_archive(42)
    assert archive['provider-1']['order_status'] == OrderStatus.COMPLETED.value
    create.assert_awaited_once()


@pytest.mark.asyncio
async def test_provider_awaiting_status_is_never_recovered_as_payment(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    assert not state.orders.documents[0]['payment_started']
    await place_paid_orders_to_que.place_paid_order(draft)
    await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    monkeypatch.setattr(standard_order.api, 'create_new_order', AsyncMock(return_value='provider-1'))
    monkeypatch.setattr(standard_order.users, 'get_user_platform', AsyncMock(return_value='tg_bot'))
    assert await standard_order.process_standard_order(draft)
    await handle_canceled_orders.update_statuses(42, {'provider-1': {'status': 'Awaiting'}})
    # Already persisted legacy orders can still carry the old payment flag.
    await state.orders.update_one({'internal_order_id': draft.internal_order_id}, {'$set': {'payment_started': True}})

    await place_paid_orders_to_que.try_place_paid_orders()
    assert state.orders.documents[0]['order_status'] == OrderStatus.AWAITING.value
    assert not await take_into_work.try_get_orders_for_execution()
    assert not await standard_order.orders_db.get_not_accepted_orders(42)
    assert state.balance == 80
    assert len(state.transactions) == 1
    with pytest.raises(ValueError, match='already submitted'):
        await from_balance.pay_order(42, draft)

    monkeypatch.setattr(unpaid_pay.users, 'get_user_lang', AsyncMock(return_value='en'))
    show_payment = AsyncMock()
    monkeypatch.setattr(unpaid_pay, 'send_payment_keyboard', show_payment)
    query = SimpleNamespace(from_user=SimpleNamespace(id=42), data=unpaid_pay.callback_template + draft.internal_order_id,
                            answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
    await unpaid_pay._(query, AsyncMock())
    show_payment.assert_not_awaited()
    query.message.edit_text.assert_awaited_once()


class RefundState:
    def __init__(self, total_amount=100, quantity=5):
        queued_order = order(amount=total_amount, quantity=quantity)
        queued_order.backend_order_id = 'provider-1'
        self.users = MemoryCollection([{'id': 42, 'balance': 100}])
        self.order_records = MemoryCollection([{
            'user_id': 42,
            'current_orders': {'provider-1': model_data(queued_order)},
        }])
        self.orders = MemoryCollection([model_data(queued_order)])
        self.balance_operations = MemoryCollection()
        self.transactions_collection = MemoryCollection()

    @property
    def balance(self):
        return self.users.documents[0]['balance']

    @property
    def transactions(self):
        return [TransactionItem(**document) for document in self.transactions_collection.documents]


def install_refund_state(monkeypatch, state):
    monkeypatch.setattr(loader, 'db_users', state.users)
    monkeypatch.setattr(loader, 'db_orders', state.order_records)
    monkeypatch.setattr(loader, 'db', {
        'main_orders_queue': state.orders,
        'balance_operation_receipts': state.balance_operations,
    })
    monkeypatch.setattr(loader, 'motor_client', {'isolated_tests': {'transactions': state.transactions_collection}})
    monkeypatch.setattr(handle_canceled_orders.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(handle_canceled_orders.usd, 'notification_amount',
                        AsyncMock(side_effect=lambda _uid, amount: (amount, 'RUB')))
    monkeypatch.setattr(handle_canceled_orders.bot, 'send_message', AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize('remains', [-1, 6, None])
async def test_partial_refund_rejects_negative_or_excess_remains(monkeypatch, remains):
    state = RefundState(total_amount=100, quantity=5)
    install_refund_state(monkeypatch, state)

    status_info = {'status': 'Partial'}
    if remains is not None:
        status_info['remains'] = remains
    was_refunded = await handle_canceled_orders.return_money_for_canceled_or_partial_order(
        42, 'provider-1', status_info,
    )

    assert not was_refunded
    assert state.balance == 100
    assert state.transactions == []


@pytest.mark.asyncio
async def test_parallel_full_refund_credits_and_logs_only_once(monkeypatch):
    state = RefundState()
    install_refund_state(monkeypatch, state)

    results = await asyncio.gather(*(
        handle_canceled_orders.return_money_for_canceled_or_partial_order(
            42, 'provider-1', {'status': 'Canceled'}
        ) for _ in range(2)
    ))

    assert results == [True, True]
    assert state.balance == 200
    assert len(state.transactions) == 1
    assert_conservation(100, 0, 100, 0, state.balance)


@pytest.mark.asyncio
async def test_partial_refund_rounds_to_cents_and_replays_once(monkeypatch):
    state = RefundState(total_amount=100, quantity=3)
    install_refund_state(monkeypatch, state)
    status = {'status': 'Partial', 'remains': 1}

    await handle_canceled_orders.return_money_for_canceled_or_partial_order(42, 'provider-1', status)
    await handle_canceled_orders.return_money_for_canceled_or_partial_order(42, 'provider-1', status)

    refunds = [item for item in state.transactions if item.transaction_type == TransactionType.REFUND]
    assert state.balance == 133.33
    assert len(refunds) == 1
    assert refunds[0].amount == 33.33
    assert refunds[0].amount <= 100
    assert_conservation(100, 0, 33.33, 0, state.balance)


@pytest.mark.asyncio
async def test_partial_refund_cannot_round_to_a_full_refund(monkeypatch):
    state = RefundState(total_amount=0.01, quantity=2)
    install_refund_state(monkeypatch, state)

    assert await handle_canceled_orders.return_money_for_canceled_or_partial_order(
        42, 'provider-1', {'status': 'Partial', 'remains': 1}
    )
    assert state.balance == 100
    assert state.transactions == []


@pytest.mark.asyncio
@pytest.mark.parametrize('quantity,orders_count,expected_refund', [
    (60, 0, 0.90),
    (60, 2, 0.30),
    (60, 3, 0.00),
    (60, None, None),
    (60, 4, None),
    (32, 1, None),
    (32, 0, 0.90),
])
async def test_subscription_refund_covers_generated_orders(monkeypatch, quantity, orders_count, expected_refund):
    state = RefundState(total_amount=0.90, quantity=quantity)
    for document in (state.orders.documents[0], state.order_records.documents[0]['current_orders']['provider-1']):
        document.update(provider_service_type='Subscriptions', subscription_posts=3,
                        subscription_min=1, subscription_max=20)
    install_refund_state(monkeypatch, state)

    refunded = await handle_canceled_orders.return_money_for_canceled_or_partial_order(
        42, 'provider-1', {'status': 'Canceled', 'orders_count': orders_count},
    )

    if expected_refund is None:
        assert not refunded
        assert state.balance == 100
        assert state.transactions == []
    else:
        assert refunded
        assert state.balance == round(100 + expected_refund, 2)
        refunds = [item.amount for item in state.transactions]
        assert refunds == ([expected_refund] if expected_refund else [])


@pytest.mark.asyncio
async def test_unknown_provider_status_keeps_order_available_for_later_refund(monkeypatch):
    state = RefundState()
    install_refund_state(monkeypatch, state)
    archive = AsyncMock()
    monkeypatch.setattr(handle_canceled_orders.orders, 'move_orders_to_archive', archive)
    initial_status = state.orders.documents[0]['order_status']

    unknown = {'provider-1': {'status': 'Unrecognized'}}
    await handle_canceled_orders.update_statuses(42, unknown)
    await handle_canceled_orders.remove_orders_to_history_and_return_money_for_canceled_orders(42, unknown)
    assert state.orders.documents[0]['order_status'] == initial_status
    archive.assert_not_awaited()

    await handle_canceled_orders.update_statuses(42, {'provider-1': {'status': 'Pending'}})
    assert state.orders.documents[0]['order_status'] == OrderStatus.PENDING.value
    await handle_canceled_orders.update_statuses(42, {'provider-1': {'status': 'Processing'}})
    assert state.orders.documents[0]['order_status'] == OrderStatus.IN_PROGRESS.value

    canceled = {'provider-1': {'status': 'Canceled'}}
    await handle_canceled_orders.update_statuses(42, canceled)
    await handle_canceled_orders.remove_orders_to_history_and_return_money_for_canceled_orders(42, canceled)
    assert state.balance == 200
    archive.assert_awaited_once_with(42, 'provider-1')


@pytest.mark.asyncio
async def test_completed_subscription_requires_all_expected_posts(monkeypatch):
    state = RefundState(total_amount=0.90, quantity=60)
    state.order_records.documents[0]['current_orders']['provider-1'].update(
        provider_service_type='Subscriptions', subscription_posts=3,
    )
    install_refund_state(monkeypatch, state)
    archive = AsyncMock()
    monkeypatch.setattr(handle_canceled_orders.orders, 'move_orders_to_archive', archive)
    for count in (None, 2):
        await handle_canceled_orders.remove_orders_to_history_and_return_money_for_canceled_orders(
            42, {'provider-1': {'status': 'Completed', 'orders_count': count}},
        )
    archive.assert_not_awaited()
    await handle_canceled_orders.remove_orders_to_history_and_return_money_for_canceled_orders(
        42, {'provider-1': {'status': 'Completed', 'orders_count': 3}},
    )
    archive.assert_awaited_once_with(42, 'provider-1')


@pytest.mark.asyncio
async def test_refund_retry_repairs_ledger_after_credit_commits(monkeypatch):
    state = RefundState()
    install_refund_state(monkeypatch, state)
    state.transactions_collection.fail_next_upsert = True
    with pytest.raises(RuntimeError, match='transaction-log outage'):
        await handle_canceled_orders.return_money_for_canceled_or_partial_order(
            42, 'provider-1', {'status': 'Canceled'}
        )

    await handle_canceled_orders.update_statuses(42, {'provider-1': {'status': 'Canceled'}})
    refund_source = state.order_records.documents[0]['current_orders']['provider-1']
    assert refund_source['refund_state'] == 'crediting'
    assert refund_source['refund_amount_rub'] == 100

    await handle_canceled_orders.return_money_for_canceled_or_partial_order(
        42, 'provider-1', {'status': 'Canceled'}
    )

    assert state.balance == 200
    assert len(state.transactions) == 1
    assert_conservation(100, 0, 100, 0, state.balance)


@pytest.mark.asyncio
async def test_not_accepted_order_cancel_refunds_once(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    await from_balance.pay_order(42, paid_order)
    await cancel_order.orders.add_not_accepted_order(paid_order)
    monkeypatch.setattr(cancel_order.admin, 'remove_order_from_main_queue', AsyncMock())
    monkeypatch.setattr(cancel_order.admin, 'remove_order_from_execution_queue', AsyncMock())

    first = await cancel_order.cancel_not_accepted_order_by_internal_order_id(42, paid_order.internal_order_id)
    second = await cancel_order.cancel_not_accepted_order_by_internal_order_id(42, paid_order.internal_order_id)

    assert first == (True, 20)
    assert second == (False, None)
    assert state.balance == 100
    assert sum(item.amount for item in state.transactions
               if item.transaction_type == TransactionType.REVERSAL) == 20
    assert len(state.transactions) == 2
    assert_conservation(100, 0, 20, 20, state.balance)


@pytest.mark.asyncio
async def test_pending_cancel_recovery_refunds_after_crash_without_second_user_action(monkeypatch):
    from busines_logic.order_managment import place_paid_orders_to_que

    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    await from_balance.pay_order(42, paid_order)
    await cancel_order.orders.add_not_accepted_order(paid_order)
    monkeypatch.setattr(cancel_order.admin, 'remove_order_from_main_queue', AsyncMock())
    monkeypatch.setattr(cancel_order.admin, 'remove_order_from_execution_queue', AsyncMock())

    cancel = cancel_order.orders.cancel_order
    monkeypatch.setattr(cancel_order.orders, 'cancel_order', AsyncMock(side_effect=RuntimeError(
        'injected crash after cancellation claim'
    )))
    with pytest.raises(RuntimeError, match='cancellation claim'):
        await cancel_order.cancel_not_accepted_order_by_internal_order_id(42, paid_order.internal_order_id)

    assert state.balance == 80
    assert state.orders.documents[0]['order_status'] == OrderStatus.CANCELED.value
    assert state.orders.documents[0]['refund_state'] == 'crediting'
    assert len(state.transactions) == 1

    monkeypatch.setattr(cancel_order.orders, 'cancel_order', cancel)
    await place_paid_orders_to_que.try_place_paid_orders()

    assert state.balance == 100
    assert state.orders.documents[0]['is_money_returned'] is True
    assert state.orders.documents[0]['refund_state'] == 'done'
    refunds = [item for item in state.transactions if item.transaction_type == TransactionType.REVERSAL]
    assert len(refunds) == 1
    assert refunds[0].amount == 20
    assert_conservation(100, 0, 20, 20, state.balance)


@pytest.mark.asyncio
async def test_cancel_recovery_reconstructs_missing_refund_source_after_claim(monkeypatch):
    draft = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    await from_balance.pay_order(42, draft)
    assert await from_balance.orders_queue.claim_cancellation(draft.internal_order_id, 42)
    assert not await cancel_order.orders.get_not_accepted_orders(42)

    await place_paid_orders_to_que.try_place_paid_orders()
    await place_paid_orders_to_que.try_place_paid_orders()

    assert state.balance == 100
    assert state.orders.documents[0]['refund_state'] == 'done'
    assert state.orders.documents[0]['refund_amount_rub'] == 20
    assert state.orders.documents[0]['is_money_returned'] is True
    assert len(state.transactions) == 2
    assert not await cancel_order.orders.get_not_accepted_orders(42)


@pytest.mark.asyncio
async def test_subscription_provider_payload_preserves_saved_service_parameters(monkeypatch):
    from utils import api

    create = AsyncMock(return_value='subscription:provider-1')
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    subscription = order(amount=30, quantity=3)
    subscription.provider_service_type = api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE

    result = await standard_order.create_order(subscription)

    assert result == 'subscription:provider-1'
    create.assert_awaited_once_with(
        '1', subscription.url, 3,
        provider_service_type=api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE,
        subscription_posts=3, subscription_min=1, subscription_max=5,
    )


@pytest.mark.asyncio
async def test_uncertain_standard_provider_result_is_not_retried_or_refunded(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    await from_balance.pay_order(42, paid_order)
    await from_balance.orders_queue.mark_pending(paid_order.internal_order_id)
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    create = AsyncMock(side_effect=TimeoutError('lost create response'))
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)

    with pytest.raises(asyncio.TimeoutError):
        await standard_order.process_standard_order(paid_order)
    retry = await standard_order.process_standard_order(paid_order)

    assert retry is False
    create.assert_awaited_once()
    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['provider_submission_state'] == 'unknown'
    assert await from_balance.orders_queue.claim_cancellation(paid_order.internal_order_id, 42) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('status_code', [408, 409, 500])
async def test_ambiguous_standard_provider_http_error_is_held_for_reconciliation(monkeypatch, status_code):
    from utils import api

    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    await from_balance.pay_order(42, paid_order)
    await from_balance.orders_queue.mark_pending(paid_order.internal_order_id)
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    error = api.ProviderOrderCreateError(status_code, 'uncertain', 'body', 'https://provider.test/order')
    create = AsyncMock(side_effect=error)
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)

    with pytest.raises(api.ProviderOrderCreateError):
        await standard_order.process_standard_order(paid_order)
    assert await standard_order.process_standard_order(paid_order) is False

    create.assert_awaited_once()
    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['provider_submission_state'] == 'unknown'
    assert await from_balance.orders_queue.claim_cancellation(paid_order.internal_order_id, 42) is None


@pytest.mark.asyncio
async def test_standard_provider_success_retry_reuses_saved_provider_id(monkeypatch):
    paid_order = order(amount=20)
    state = await payment_oracle_setup(monkeypatch, 100, [paid_order])
    await from_balance.pay_order(42, paid_order)
    await from_balance.orders_queue.mark_pending(paid_order.internal_order_id)
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    create = AsyncMock(return_value='provider-1')
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(standard_order.users, 'get_user_platform', AsyncMock(return_value='tg_bot'))
    monkeypatch.setattr(standard_order.orders_db, 'new_order', AsyncMock())
    monkeypatch.setattr(standard_order.orders_db, 'remove_not_accepted_order', AsyncMock())
    monkeypatch.setattr(standard_order.admin, 'remove_order_from_execution_queue', AsyncMock())

    assert await standard_order.process_standard_order(paid_order)
    assert await standard_order.process_standard_order(paid_order)

    create.assert_awaited_once()
    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['backend_order_id'] == 'provider-1'
    assert state.orders.documents[0]['provider_submission_state'] == 'succeeded'


@pytest.mark.asyncio
async def test_stars_order_failure_refunds_rub_once_and_uses_integer_user_id(monkeypatch):
    stars_order = order(amount=20, service_type=ServiceType.TG_STARS)
    state = await payment_oracle_setup(monkeypatch, 100, [stars_order])
    await from_balance.pay_order(42, stars_order)
    await from_balance.orders_queue.mark_pending(stars_order.internal_order_id)
    monkeypatch.setattr(tg_stars_order, 'buy_stars', AsyncMock(return_value={
        'error': 'No Telegram users found',
    }))
    monkeypatch.setattr(tg_stars_order.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(tg_stars_order.admin, 'remove_order_from_execution_queue', AsyncMock())
    monkeypatch.setattr(tg_stars_order.orders_db, 'update_active_order', AsyncMock())
    monkeypatch.setattr(tg_stars_order.orders_db, 'move_orders_to_archive', AsyncMock())
    monkeypatch.setattr(tg_stars_order.orders_db, 'remove_not_accepted_order', AsyncMock())
    monkeypatch.setattr(tg_stars_order.bot, 'send_message', AsyncMock())

    with pytest.raises(tg_stars_order.InvalidUsernameError):
        await tg_stars_order.process_tg_stars_order(stars_order)

    refunds = [item for item in state.transactions
               if item.transaction_type in (TransactionType.REFUND, TransactionType.REVERSAL)]
    assert state.balance == 100
    assert len(refunds) == 1
    assert refunds[0].amount == 20
    assert_conservation(100, 0, sum(item.amount for item in refunds), 20, state.balance)


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [
    {'error': 'lost response', 'uncertain': True},
    None,
    {},
    {'unexpected': 1},
    {'Successful': False},
    {'Successful': 'true'},
    {'error': 'PaymentGetInfoError: Not enough balance'},
    {'PaymentGetInfoError': True, 'error': 'No Telegram users found'},
    {'Successful': True, 'error': 'No Telegram users found'},
    {'Successful': True, 'error': 'Not enough balance'},
    {'error': 'Not enough balance; No Telegram users found'},
])
async def test_uncertain_stars_result_is_not_retried_cancelled_or_refunded(monkeypatch, response):
    stars_order = order(amount=20, service_type=ServiceType.TG_STARS)
    state = await payment_oracle_setup(monkeypatch, 100, [stars_order])
    await from_balance.pay_order(42, stars_order)
    await from_balance.orders_queue.mark_pending(stars_order.internal_order_id)
    buy = AsyncMock(return_value=response)
    monkeypatch.setattr(tg_stars_order, 'buy_stars', buy)

    with pytest.raises(tg_stars_order.OrderProcessingError, match='result unknown'):
        await tg_stars_order.process_tg_stars_order(stars_order)
    assert not await tg_stars_order.process_tg_stars_order(stars_order)
    assert await from_balance.orders_queue.claim_cancellation(stars_order.internal_order_id, 42) is None

    buy.assert_awaited_once()
    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['provider_submission_state'] == 'unknown'


@pytest.mark.asyncio
async def test_legacy_unrecognized_stars_rejection_cannot_be_refunded(monkeypatch):
    draft = order(amount=20, service_type=ServiceType.TG_STARS)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    await from_balance.pay_order(42, draft)
    await from_balance.orders_queue.mark_pending(draft.internal_order_id)
    await state.orders.update_one({'internal_order_id': draft.internal_order_id}, {'$set': {
        'provider_submission_state': 'rejected', 'provider_error_message': '',
    }})
    assert await from_balance.orders_queue.claim_cancellation(draft.internal_order_id, 42) is None
    assert not await tg_stars_order.process_tg_stars_order(draft)
    assert state.balance == 80
    assert len(state.transactions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_rejection', [False, True])
async def test_stars_insufficient_provider_balance_can_retry_without_duplicate_purchase(monkeypatch, legacy_rejection):
    draft = order(amount=20, service_type=ServiceType.TG_STARS)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await place_paid_orders_to_que.place_paid_order(draft)
    await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(tg_stars_order.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(tg_stars_order.bot, 'send_message', AsyncMock())
    success = {'Successful': True, 'error': None}
    results = [success] if legacy_rejection else [{'error': 'Not enough balance in provider wallet'}, success]
    buy = AsyncMock(side_effect=results)
    monkeypatch.setattr(tg_stars_order, 'buy_stars', buy)
    if legacy_rejection:
        await state.orders.update_one({'internal_order_id': draft.internal_order_id}, {'$set': {
            'provider_submission_state': 'rejected', 'provider_error_message': 'Not enough balance in provider wallet',
        }})
        await tg_stars_order.orders_db.new_order('telegram', draft)
    else:
        with pytest.raises(tg_stars_order.InsufficientBalanceError):
            await tg_stars_order.process_tg_stars_order(draft)
        assert state.orders.documents[0]['provider_submission_state'] == 'retryable'
        assert not await tg_stars_order.orders_db.get_current_orders(42)

    assert await tg_stars_order.process_tg_stars_order(draft)
    assert not await tg_stars_order.process_tg_stars_order(draft)
    assert buy.await_count == len(results)
    assert state.balance == 80
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['order_status'] == OrderStatus.COMPLETED.value
    assert not await tg_stars_order.orders_db.get_current_orders(42)
    archive = await tg_stars_order.orders_db.get_orders_from_archive(42)
    assert archive[draft.internal_order_id]['order_status'] == OrderStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.parametrize('service_type', [ServiceType.STANDARD, ServiceType.TG_STARS])
async def test_unprofitable_order_after_provider_cost_change_is_refunded_without_submission(monkeypatch, service_type):
    draft = order(amount=100, service_type=service_type)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await place_paid_orders_to_que.place_paid_order(draft)
    await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value={
        'service': 1, 'type': 'Default', 'rate': 101000, 'min': 1, 'max': 1000000,
    }))
    monkeypatch.setattr(tg_stars_order.usdt, 'to_rub_rate', AsyncMock(return_value=6000))
    create = AsyncMock()
    buy = AsyncMock()
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(tg_stars_order, 'buy_stars', buy)
    monkeypatch.setattr(cancel_order.bot, 'send_message', AsyncMock())
    process = (standard_order.process_standard_order if service_type == ServiceType.STANDARD
               else tg_stars_order.process_tg_stars_order)

    assert not await process(draft)
    assert not await process(draft)
    assert state.balance == 100
    assert len(state.transactions) == 2
    assert state.orders.documents[0]['refund_state'] == 'done'
    assert state.orders.documents[0]['order_status'] == OrderStatus.CANCELED.value
    assert not await take_into_work.try_get_orders_for_execution()
    create.assert_not_awaited()
    buy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('service_type', [ServiceType.STANDARD, ServiceType.TG_STARS])
async def test_unavailable_current_cost_leaves_paid_order_retryable(monkeypatch, service_type):
    draft = order(amount=100, service_type=service_type)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await from_balance.orders_queue.mark_pending(draft.internal_order_id)
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value=None))
    monkeypatch.setattr(tg_stars_order.usdt, 'to_rub_rate', AsyncMock(return_value=None))
    create = AsyncMock()
    buy = AsyncMock()
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(tg_stars_order, 'buy_stars', buy)
    process = (standard_order.process_standard_order if service_type == ServiceType.STANDARD
               else tg_stars_order.process_tg_stars_order)
    error = RuntimeError if service_type == ServiceType.STANDARD else tg_stars_order.OrderProcessingError

    with pytest.raises(error, match='unavailable'):
        await process(draft)

    assert state.balance == 0
    assert len(state.transactions) == 1
    assert state.orders.documents[0]['provider_submission_state'] is None
    assert state.orders.documents[0]['order_status'] == OrderStatus.PENDING.value
    create.assert_not_awaited()
    buy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('new_fields', [{'type': 'Subscriptions'}, {'min': 2}, {'max': 0}, {'rate': 0}])
async def test_invalid_current_standard_catalog_never_submits(monkeypatch, new_fields):
    draft = order(amount=100)
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await from_balance.orders_queue.mark_pending(draft.internal_order_id)
    catalog = {'service': 1, 'type': 'Default', 'rate': 100, 'min': 1, 'max': 1000}
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value=dict(catalog, **new_fields)))
    create = AsyncMock()
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(cancel_order.bot, 'send_message', AsyncMock())

    if new_fields in ({'max': 0}, {'rate': 0}):
        with pytest.raises(RuntimeError, match='invalid'):
            await standard_order.process_standard_order(draft)
        assert state.balance == 0
        assert state.orders.documents[0]['order_status'] == OrderStatus.PENDING.value
    else:
        assert not await standard_order.process_standard_order(draft)
        assert state.balance == 100
        assert state.orders.documents[0]['order_status'] == OrderStatus.CANCELED.value
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('quantity,posts', [(450, 3), (400, 2)])
async def test_legacy_under_reserved_or_too_few_subscription_posts_is_refunded(monkeypatch, quantity, posts):
    draft = order(amount=100, quantity=quantity)
    draft.service_id = 262
    draft.provider_service_type = 'Subscriptions'
    draft.subscription_posts = posts
    draft.subscription_min = 100
    draft.subscription_max = 200
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await place_paid_orders_to_que.place_paid_order(draft)
    await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value={
        'service': 262, 'type': 'Subscriptions', 'rate': 100, 'min': 1, 'max': 1000,
    }))
    create = AsyncMock()
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(cancel_order.bot, 'send_message', AsyncMock())

    assert not await standard_order.process_standard_order(draft)
    assert not await standard_order.process_standard_order(draft)

    assert state.balance == 100
    assert len(state.transactions) == 2
    assert state.orders.documents[0]['order_status'] == OrderStatus.CANCELED.value
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_with_maximum_reserved_uses_original_provider_range(monkeypatch):
    draft = order(amount=100, quantity=600)
    draft.service_id = 262
    draft.provider_service_type = 'Subscriptions'
    draft.subscription_posts = 3
    draft.subscription_min = 100
    draft.subscription_max = 200
    state = await payment_oracle_setup(monkeypatch, 100, [draft])
    assert await from_balance.pay_order(42, draft)
    await place_paid_orders_to_que.place_paid_order(draft)
    await take_into_work.try_get_orders_for_execution()
    monkeypatch.setattr(standard_order.api, 'get_service', AsyncMock(return_value={
        'service': 262, 'type': 'Subscriptions', 'rate': 100, 'min': 1, 'max': 1000,
    }))
    monkeypatch.setattr(standard_order.api, 'get_account_balance', AsyncMock(return_value=100))
    create = AsyncMock(return_value='subscription:provider-1')
    monkeypatch.setattr(standard_order.api, 'create_new_order', create)
    monkeypatch.setattr(standard_order.users, 'get_user_platform', AsyncMock(return_value='tg_bot'))

    assert await standard_order.process_standard_order(draft)

    create.assert_awaited_once_with('262', draft.url, 600, provider_service_type='Subscriptions',
                                    subscription_posts=3, subscription_min=100, subscription_max=200)
    assert state.balance == 0
    assert state.orders.documents[0]['provider_submission_state'] == 'succeeded'


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['timeout', 'server_error', 'http_conflict'])
async def test_stars_provider_ambiguous_response_is_not_retried(failure, monkeypatch):
    provider = SimpleNamespace(calls=0)

    class Response:
        status = {'server_error': 500, 'http_conflict': 400}.get(failure, 200)

        async def json(self):
            if failure == 'http_conflict':
                return {'Successful': True}
            return {'error': 'ambiguous response'}

    class Request:
        async def __aenter__(self):
            provider.calls += 1
            if failure == 'timeout':
                raise TimeoutError('response lost after remote call')
            return Response()

        async def __aexit__(self, *_args):
            return False

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def post(self, *_args, **_kwargs):
            return Request()

    monkeypatch.setattr(tg_stars_order.aiohttp, 'ClientSession', Session)

    result = await tg_stars_order.buy_stars('target', 10)

    assert provider.calls == 1
    assert result['uncertain'] is True


@pytest.mark.asyncio
async def test_provider_timeout_after_acceptance_does_not_create_duplicate(monkeypatch):
    from utils import api

    provider = SimpleNamespace(calls=0, accepted=0)

    class Response:
        status = 200
        reason = 'OK'
        headers: ClassVar[dict[str, str]] = {'Content-Type': 'application/json'}
        url = 'https://provider.example.test/order'

        async def text(self):
            return '{"order": "provider-1"}'

    class Request:
        async def __aenter__(self):
            provider.calls += 1
            provider.accepted += 1
            if provider.calls == 1:
                raise TimeoutError('response lost after provider accepted order')
            return Response()

        async def __aexit__(self, *_args):
            return False

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def get(self, *_args, **_kwargs):
            return Request()

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(api.aiohttp, 'ClientSession', Session)
    monkeypatch.setattr(api.asyncio, 'sleep', no_wait)
    monkeypatch.setattr(api, '_build_api_url', lambda _method, _params: 'https://provider.example.test/order')
    monkeypatch.setattr(api, '_send_admin_log', AsyncMock())

    await api.create_new_order('1', 'https://example.test/target', 1)

    assert provider.accepted == 1
