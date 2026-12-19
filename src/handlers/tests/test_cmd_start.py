import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import DuplicateKeyError

import loader
from core.db import users
from handlers import cmd_start
from handlers.payment_processing.tests.mongo_model import MemoryCollection


@pytest.mark.asyncio
@pytest.mark.parametrize('duplicate_key', [False, True])
async def test_parallel_starts_register_and_award_once(monkeypatch, duplicate_key):
    collection = MemoryCollection()
    monkeypatch.setattr(loader, 'db_users', collection)
    await users.init()
    assert ('id', True, False) in collection.indexes

    # Let both handlers reach the write before either can finish registration.
    barrier = asyncio.Barrier(2)
    update_one = collection.update_one

    async def concurrent_upsert(query, update, upsert=False):
        await barrier.wait()
        if duplicate_key and collection.documents:
            raise DuplicateKeyError('Concurrent insert')
        return await update_one(query, update, upsert=upsert)

    async def concurrent_insert(doc):
        await barrier.wait()
        if duplicate_key and collection.documents:
            raise DuplicateKeyError('Concurrent insert')
        collection.documents.append(doc)

    monkeypatch.setattr(collection, 'insert_one', concurrent_insert, raising=False)
    monkeypatch.setattr(collection, 'update_one', concurrent_upsert)
    monkeypatch.setattr(cmd_start, 'register_new_referral', AsyncMock())
    monkeypatch.setattr(cmd_start.promo, 'is_completed', AsyncMock(return_value=False))
    monkeypatch.setattr(cmd_start.promo, 'add_participant', AsyncMock())
    monkeypatch.setattr(cmd_start.promo, 'complete_pending_credit', AsyncMock(return_value=False))
    monkeypatch.setattr(cmd_start, 'return_to_menu', AsyncMock())
    monkeypatch.setattr(cmd_start.commands, 'set_commands', AsyncMock())
    msg = SimpleNamespace(
        chat=SimpleNamespace(type='private'),
        from_user=SimpleNamespace(id=42, username=None, full_name='Test', language_code='ru'),
        answer=AsyncMock(),
    )
    command = SimpleNamespace(args='ref7')
    async with asyncio.timeout(3):
        await asyncio.gather(*(cmd_start.handle_start(msg, command, AsyncMock()) for _ in range(2)))

    user, = collection.documents
    assert user['id'] == 42
    assert user['balance'] == 0
    assert user['lang'] == 'ru'
    assert user['is_active'] is True
    cmd_start.register_new_referral.assert_awaited_once_with(7, 42)
    cmd_start.promo.add_participant.assert_awaited_once_with('balance_for_new_users', 42)
    cmd_start.return_to_menu.assert_awaited_once()
    assert msg.answer.await_count == 3


@pytest.mark.asyncio
async def test_register_preserves_existing_user(monkeypatch):
    legacy = {'id': 42, 'balance': 17.5, 'lang': 'en', 'is_active': False, 'invited_by': 7}
    collection = MemoryCollection([legacy])
    monkeypatch.setattr(loader, 'db_users', collection)

    assert await users.register(42, 'new', 'New', 'ru') is False
    assert collection.documents == [legacy]


@pytest.mark.asyncio
async def test_parallel_registration_initializes_legacy_referral_stub_once(monkeypatch):
    collection = MemoryCollection([{'id': 42, 'referrals': {'referral_list': [7]}}])
    monkeypatch.setattr(loader, 'db_users', collection)
    result = await asyncio.gather(*(users.register(42, None, 'Test', 'ru') for _ in range(2)))
    assert sorted(result) == [False, True]
    user, = collection.documents
    assert user['balance'] == 0
    assert user['lang'] == 'ru'
    assert user['referrals']['referral_list'] == [7]


@pytest.mark.asyncio
async def test_register_propagates_duplicate_key_without_matching_user(monkeypatch):
    collection = MemoryCollection([{'id': 7}])
    monkeypatch.setattr(loader, 'db_users', collection)
    monkeypatch.setattr(collection, 'update_one', AsyncMock(side_effect=DuplicateKeyError('Other index')))

    with pytest.raises(DuplicateKeyError):
        await users.register(42, None, 'Test', 'en')
