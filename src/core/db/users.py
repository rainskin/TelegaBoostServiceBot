from datetime import datetime
from hashlib import sha256
from math import isfinite
from typing import List

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import loader


class Users:

    def __init__(self):
        self.default_datetime_format = '%d-%m-%Y %H:%M'

    async def init(self):
        await self.collection.create_index('id', unique=True)

    async def _bind_balance_operation(self, user_id: int, amount: float, operation_id: str):
        key = sha256(operation_id.encode()).hexdigest()
        collection = loader.db['balance_operation_receipts']
        try:
            doc = await collection.find_one_and_update(
                {'_id': key}, {'$setOnInsert': {'user_id': user_id, 'amount': amount}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            doc = await collection.find_one({'_id': key})
        if not doc or doc.get('user_id') != user_id or doc.get('amount') != amount:
            raise ValueError('Balance operation owner or amount mismatch')

    @property
    def collection(self):
        if loader.db_users is None:
            raise RuntimeError("Database not initialized. Call await loader.init_db() first.")
        return loader.db_users

    async def register(self, _id: int, username: str | None, name: str, lang: str) -> bool:
        """Только вызов, создавший пользователя, запускает бонусы регистрации."""
        date = datetime.now().strftime(self.default_datetime_format)

        doc = {
            'balance': 0,
            'username': username,
            'name': name,
            'lang': lang,
            'registration_date': date,
            'platform': 'tg_bot',
            'is_active': True,
        }

        try:
            result = await self.collection.update_one({'id': _id}, {'$setOnInsert': doc}, upsert=True)
        except DuplicateKeyError:
            # Другой процесс мог зарегистрировать этот id между поиском и вставкой.
            if await self.collection.find_one({'id': _id}, {'_id': 1}) is None:
                raise
        else:
            if result.upserted_id is not None:
                return True

        # Earlier referral upserts could leave an ID without a user account.
        # Only one registration may initialize such a record, and existing
        # referral metadata survives the promotion.
        stub = await self.collection.find_one_and_update(
            {'id': _id, 'balance': {'$exists': False}, 'registration_date': {'$exists': False}},
            {'$set': doc}, return_document=ReturnDocument.AFTER,
        )
        return stub is not None

    async def get_user_lang(self, user_id: int) -> str | None:
        doc = await self.collection.find_one({'id': user_id}, {'lang': 1})
        return doc.get('lang') if doc else None

    async def is_registered(self, user_id: int) -> bool:
        # Older referral upserts may have created stubs without an account balance.
        return await self.collection.find_one({'id': user_id, 'balance': {'$exists': True}}, {'id': 1}) is not None

    async def get_user_currency(self, user_id: int) -> str:
        doc = await self.collection.find_one({'id': user_id}, {'currency': 1})
        return 'USD' if doc and doc.get('currency') == 'USD' else 'RUB'

    async def switch_currency(self, user_id: int, currency: str):
        if currency not in ('RUB', 'USD'):
            raise ValueError('Unsupported currency')
        await self.collection.update_one({'id': user_id}, {'$set': {'currency': currency}})

    async def credit_once(self, user_id: int, amount: float, operation_id: str, referral=False):
        """Atomically credit and persist a receipt, including across process restarts.

        MongoDB 4.2+ pipeline updates keep the balance and deduplication marker in
        one document. A retry can repair the transaction log without another credit.
        """
        if not isfinite(amount) or amount <= 0 or round(amount, 2) != amount or not operation_id.strip():
            raise ValueError('Invalid credit amount')
        await self._bind_balance_operation(user_id, amount, operation_id)
        key = sha256(operation_id.encode()).hexdigest()
        marker = f'credit_receipts.{key}'
        changes = {'balance': {'$round': [{'$add': [{'$ifNull': ['$balance', 0]}, amount]}, 2]}}
        if referral:
            changes['referrals.total_reward'] = {
                '$add': [{'$ifNull': ['$referrals.total_reward', 0]}, amount]
            }
        doc = await self.collection.find_one_and_update(
            {'id': user_id, marker: {'$exists': False}},
            [{'$set': changes}, {'$set': {marker: {'amount': amount, 'balance_after': '$balance'}}}],
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            doc = await self.collection.find_one({'id': user_id}, {marker: 1})
        if not doc or key not in doc.get('credit_receipts', {}):
            raise ValueError('User not found')
        receipt = doc['credit_receipts'][key]
        if receipt['amount'] != amount:
            raise ValueError('Credit operation amount mismatch')
        return receipt

    async def get_username(self, user_id: int) -> str | None:
        doc = await self.collection.find_one({'id': user_id}, {'username': 1})
        return doc.get('username') if doc else None

    async def debit_once(self, user_id: int, amount: float, operation_id: str, payment_attempt: str):
        """Reserve order funds once, without overwriting concurrent deposits/debits."""
        if not isfinite(amount) or amount <= 0 or round(amount, 2) != amount or not operation_id.strip():
            raise ValueError('Invalid debit amount')
        await self._bind_balance_operation(user_id, amount, operation_id)
        key = sha256(operation_id.encode()).hexdigest()
        marker = f'debit_receipts.{key}'
        rejection = f'debit_rejections.{payment_attempt}'
        doc = await self.collection.find_one_and_update(
            {'id': user_id, 'balance': {'$gte': amount}, marker: {'$exists': False},
             rejection: {'$exists': False}},
            [{'$set': {'balance': {'$round': [{'$subtract': ['$balance', amount]}, 2]}}},
             {'$set': {marker: {'amount': amount, 'balance_after': '$balance'}}}],
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            receipt = await self.reject_debit_attempt(user_id, operation_id, payment_attempt)
        else:
            receipt = doc.get('debit_receipts', {}).get(key)
        if receipt and receipt['amount'] != amount:
            raise ValueError('Debit operation amount mismatch')
        return receipt

    async def reject_debit_attempt(self, user_id: int, operation_id: str, payment_attempt: str):
        key = sha256(operation_id.encode()).hexdigest()
        marker = f'debit_receipts.{key}'
        rejection = f'debit_rejections.{payment_attempt}'
        # A debit and its refusal fence compete on the same user document. Once
        # refused, this attempt cannot debit even after replenishment or deletion.
        await self.collection.update_one(
            {'id': user_id, marker: {'$exists': False}},
            {'$set': {rejection: True}},
        )
        doc = await self.collection.find_one({'id': user_id}, {marker: 1, rejection: 1})
        if doc is None or not (doc.get('debit_receipts', {}).get(key)
                               or doc.get('debit_rejections', {}).get(payment_attempt)):
            raise ValueError('Unable to fence order payment attempt')
        return doc.get('debit_receipts', {}).get(key)

    async def is_debit_rejected(self, user_id: int, payment_attempt: str | None):
        if not payment_attempt:
            return False
        doc = await self.collection.find_one({'id': user_id}, {f'debit_rejections.{payment_attempt}': 1})
        return bool(doc and doc.get('debit_rejections', {}).get(payment_attempt))

    async def get_debit_receipt(self, user_id: int, operation_id: str):
        key = sha256(operation_id.encode()).hexdigest()
        doc = await self.collection.find_one({'id': user_id}, {f'debit_receipts.{key}': 1})
        return doc.get('debit_receipts', {}).get(key) if doc else None

    async def switch_lang(self, user_id: int, lang: str):
        current_lang = await self.get_user_lang(user_id)
        if current_lang == lang:
            return
        await self.collection.update_one({'id': user_id}, {'$set': {'lang': lang}})

    async def get_user_platform(self, user_id: int) -> str | None:
        doc = await self.collection.find_one({'id': user_id}, {'platform': 1})
        return doc.get('platform') if doc else None

    # async def add_balance(self, user_id: int, amount: float):
    #     await self.collection.update_one(
    #         {'id': user_id},
    #         {'$inc': {'balance': round(amount, 2)}}
    #     )

    async def add_balance(self, user_id: int, amount: float) -> float:
        """Добавляет баланс и возвращает итоговую сумму после операции"""
        doc = await self.collection.find_one_and_update(
            {'id': user_id},
            {'$inc': {'balance': round(float(amount), 2)}},
            return_document=True  # ВАЖНО: возвращает документ уже с новым балансом
        )
        if doc:
            return round(doc.get('balance', 0.0), 2)
        return 0.0

    async def get_balance(self, user_id: int) -> float:
        doc = await self.collection.find_one({'id': user_id}, {'balance': 1})
        if doc:
            balance = doc.get('balance', 0)
            return round(float(balance), 2)
        return 0.0


    async def update_balance(self, user_id: int, amount: float):
        await self.collection.update_one({'id': user_id}, {'$set': {'balance': amount}})

    async def get_all_active_users_ids(self) -> List[int]:
        # В Motor distinct возвращает корутину, которую нужно await
        return await self.collection.distinct('id', {'is_active': True})

    async def update_user(self, user_id: int, data: dict):
        await self.collection.update_one({'id': user_id}, {'$set': data}, upsert=True)

    async def get_all_users_ids(self) -> List[int]:
        return await self.collection.distinct('id')

    async def set_active_status(self, user_id: int, status: bool):
        await self.collection.update_one({'id': user_id}, {'$set': {'is_active': status}}, upsert=True)

    async def is_inactive_user(self, user_id: int) -> bool:
        doc = await self.collection.find_one({'id': user_id}, {'is_active': 1})
        if not doc:
            return True # Если юзера нет, считаем его неактивным
        return not doc.get('is_active', False)

    async def add_referral(self, user_id: int, referral_id: int):
        await self.collection.update_one(
            {'id': user_id, 'balance': {'$exists': True}},
            {'$addToSet': {'referrals.referral_list': referral_id}},
        )

    async def assign_inviter(self, user_id: int, inviter_id: int):
        await self.collection.update_one({'id': user_id, 'balance': {'$exists': True}}, {'$set': {'invited_by': inviter_id}})

    async def get_inviter_id(self, user_id: int) -> int | None:
        doc = await self.collection.find_one({'id': user_id}, {'invited_by': 1})
        return doc.get('invited_by') if doc else None

    async def get_all_referrals(self, user_id: int) -> List[int]:
        doc = await self.collection.find_one({'id': user_id}, {'referrals.referral_list': 1})
        if doc and 'referrals' in doc:
            return doc['referrals'].get('referral_list', [])
        return []

    async def increment_referrals_reward(self, user_id: int, reward: float):
        await self.collection.update_one(
            {'id': user_id},
            {'$inc': {'referrals.total_reward': reward}},
            upsert=True
        )

    async def get_referrals_reward(self, user_id: int) -> float | None:
        doc = await self.collection.find_one({'id': user_id}, {'referrals.total_reward': 1})
        if doc and 'referrals' in doc:
            return doc['referrals'].get('total_reward')
        return None


users = Users()
