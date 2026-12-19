"""Contracts needed by both financial QA suites' shared Mongo model."""

import pytest

from handlers.payment_processing.tests.mongo_model import (
    MemoryCollection,
    SimulatedCrash,
)


@pytest.mark.asyncio
async def test_exists_distinguishes_null_from_missing_in_nested_fields():
    collection = MemoryCollection([{'id': 1, 'meta': {'receipt': None}}, {'id': 2}])
    present = await collection.find_one({'meta.receipt': {'$exists': True}}, {'meta.receipt': 1})
    missing = await collection.find_one({'meta.receipt': {'$exists': False}})
    assert present == {'meta': {'receipt': None}}
    assert missing == {'id': 2}


@pytest.mark.asyncio
async def test_filters_apply_all_constraints_to_the_same_field():
    collection = MemoryCollection([{'id': 1, 'balance': 20}, {'id': 2, 'balance': 30}])
    selected = await collection.find_one({'balance': {'$gte': 20, '$ne': 20}})
    assert selected == {'id': 2, 'balance': 30}
    with pytest.raises(AssertionError, match='Unsupported query operator'):
        await collection.find_one({'balance': {'$unsupported': 1}})


@pytest.mark.asyncio
async def test_pipeline_uses_stage_input_and_receipt_uses_resulting_balance():
    collection = MemoryCollection([{'id': 1, 'balance': 20}])
    updated = await collection.find_one_and_update({'id': 1}, [
        {'$set': {'balance': {'$subtract': ['$balance', 3]}, 'opening': '$balance'}},
        {'$set': {'receipt': {'amount': 3, 'balance_after': '$balance'}}},
    ])
    assert updated == {'id': 1, 'balance': 17, 'opening': 20,
                       'receipt': {'amount': 3, 'balance_after': 17}}


@pytest.mark.asyncio
async def test_upsert_creates_nested_binding_and_set_on_insert_is_not_reapplied():
    collection = MemoryCollection()
    first = await collection.update_one({'meta.operation': 'deposit-1'},
                                        {'$setOnInsert': {'amount': 25}}, upsert=True)
    second = await collection.update_one({'meta.operation': 'deposit-1'},
                                         {'$setOnInsert': {'amount': 99}}, upsert=True)
    assert first.upserted_id is not None
    assert second.upserted_id is None
    assert collection.documents == [{'meta': {'operation': 'deposit-1'}, 'amount': 25}]


@pytest.mark.asyncio
@pytest.mark.parametrize('phase,expected_balance', [('before', 20), ('after', 30)])
async def test_crash_injection_preserves_whether_write_was_committed(phase, expected_balance):
    collection = MemoryCollection([{'id': 1, 'balance': 20}])
    collection.fail_at = 1
    collection.fail_phase = phase
    with pytest.raises(SimulatedCrash):
        await collection.update_one({'id': 1}, {'$set': {'balance': 30}})
    assert collection.documents[0]['balance'] == expected_balance
