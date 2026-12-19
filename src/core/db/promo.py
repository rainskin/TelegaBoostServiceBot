from datetime import datetime
from math import isfinite

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import loader
from core.db import users
from core.db.models.transaction_item import TransactionItem
from core.db.transactions import transactions
from enums.transaction_type import TransactionType


class Promo:

    def __init__(self):
        self.default_datetime_format = '%d-%m-%Y %H:%M:%S'

    @property
    def collection(self):
        if loader.db is None:
            raise RuntimeError("Database not initialized. Call await loader.init_db() first.")
        return loader.db['promo']

    async def init(self):
        """Асинхронная инициализация промоакций"""
        await self.collection.create_index('promo_name', unique=True)
        exists = await self.collection.find_one({'promo_name': 'balance_for_new_users'})
        if not exists:
            try:
                await self.add_balance_for_new_users(0.0, 0, True)
            except DuplicateKeyError:
                if not await self.collection.find_one({'promo_name': 'balance_for_new_users'}):
                    raise

    async def add_balance_for_new_users(self, amount_rub: float, total_users: int, completed: bool):
        current_date = datetime.now().strftime(self.default_datetime_format)
        doc = {
            'promo_name': 'balance_for_new_users',
            'starting': current_date,
            'amount': amount_rub,
            'total_users': total_users,
            'remains': total_users,
            'participants': [],
            'completed': completed
        }
        await self.collection.insert_one(doc)

    async def is_completed(self, promo_name: str) -> bool:
        doc = await self.collection.find_one({'promo_name': promo_name})
        return doc.get('completed', False) if doc else True

    async def add_participant(self, promo_name: str, user_id: int) -> bool:
        while True:
            doc = await self.collection.find_one({'promo_name': promo_name})
            if not doc or doc.get('completed'):
                return False
            remains = doc.get('remains', 0)
            participants = doc.get('participants', [])
            if user_id in participants or not 0 < remains <= doc.get('total_users', 0):
                return False
            amount = doc.get('amount', 0.0)
            if not isinstance(amount, (int, float)) or not isfinite(amount) or amount <= 0 or round(amount, 2) != amount:
                return False
            claimed = await self.collection.find_one_and_update(
                {'promo_name': promo_name, 'remains': remains, 'completed': {'$ne': True}},
                {'$set': {'participants': [*participants, user_id], 'remains': remains - 1,
                          'completed': remains == 1, f'pending_credits.{user_id}': amount}},
                return_document=ReturnDocument.AFTER,
            )
            if claimed:
                break
        await self.complete_pending_credit(promo_name, user_id)
        return True

    async def complete_pending_credit(self, promo_name: str, user_id: int) -> bool:
        doc = await self.collection.find_one({'promo_name': promo_name})
        amount = doc.get('pending_credits', {}).get(str(user_id)) if doc else None
        if amount is None:
            return False
        operation_id = f'promo:{promo_name}:{user_id}'
        receipt = await users.credit_once(user_id, amount, operation_id)
        await transactions.save_credit_once(TransactionItem(
            user_id=user_id, transaction_type=TransactionType.PROMO,
            amount=amount, balance_after=receipt['balance_after'],
        ), operation_id)
        await self.collection.update_one({'promo_name': promo_name}, {'$unset': {f'pending_credits.{user_id}': ''}})
        return True


# Экземпляр
promo = Promo()
