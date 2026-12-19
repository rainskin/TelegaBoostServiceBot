from datetime import datetime

import loader
from core.db import users
from core.db.models.order_item import OrderItem
from enums.orders.order_status import OrderStatus


class Orders:
    def __init__(self):
        # Используем свойство для доступа к коллекции, чтобы избежать проблем при импорте
        self.default_datetime_format = '%d-%m-%Y %H:%M:%S'

    async def init(self):
        await self.collection.create_index('user_id', unique=True)

    async def next_internal_order_id(self, user_id: int):
        from pymongo import ReturnDocument
        from pymongo.errors import DuplicateKeyError

        prefix = f'{user_id}_N0017'
        doc = await self.collection.find_one({'user_id': user_id}) or {}
        if 'order_sequence' not in doc:
            previous = doc.get('last_internal_order')
            if previous and (not previous.startswith(prefix) or not previous.removeprefix(prefix).isdigit()):
                raise ValueError('Cannot safely initialize order counter')
            previous_number = int(previous.removeprefix(prefix)) if previous else 0
            candidates: list[str] = []
            for field in ('current_orders', 'not_accepted_orders', 'orders_archive'):
                for key, record in doc.get(field, {}).items():
                    candidates.extend((key, record.get('internal_order_id', '') if isinstance(record, dict) else ''))
            async for record in loader.db['main_orders_queue'].find({'user_id': user_id}):
                candidates.append(record.get('internal_order_id', ''))
            payment_doc = await loader.db['admin'].find_one({'payments_queue': True}) or {}
            for field in ('payments', 'successful_payments', 'failed_payments'):
                for payment_id in payment_doc.get(field, {}):
                    candidates.append(payment_id.removeprefix('SW') if payment_id.startswith('SW') else
                                      payment_id.removeprefix('S'))
            for candidate in candidates:
                if isinstance(candidate, str) and candidate.startswith(prefix) and candidate.removeprefix(prefix).isdigit():
                    previous_number = max(previous_number, int(candidate.removeprefix(prefix)))
            try:
                await self.collection.update_one(
                    {'user_id': user_id}, {'$setOnInsert': {'user_id': user_id}}, upsert=True,
                )
            except DuplicateKeyError:
                pass
            await self.collection.update_one(
                {'user_id': user_id, 'order_sequence': {'$exists': False}},
                {'$set': {'order_sequence': previous_number}},
            )
        doc = await self.collection.find_one_and_update(
            {'user_id': user_id}, {'$inc': {'order_sequence': 1}}, return_document=ReturnDocument.AFTER,
        )
        if not doc:
            raise ValueError('Order counter unavailable')
        sequence = doc['order_sequence']
        result = f'{prefix}{sequence}'
        await self.collection.update_one(
            {'user_id': user_id, 'order_sequence': sequence}, {'$set': {'last_internal_order': result}},
        )
        return result

    @property
    def collection(self):
        if loader.db_orders is None:
            raise RuntimeError("Database not initialized. Call await loader.init_db() first.")
        return loader.db_orders

    async def get_current_orders(self, user_id) -> dict | None:
        doc = await self.collection.find_one({'user_id': user_id}, {'current_orders': 1})
        return doc.get('current_orders') if doc else None

    async def get_orders_from_archive(self, user_id) -> dict | None:
        doc = await self.collection.find_one({'user_id': user_id}, {'orders_archive': 1})
        return doc.get('orders_archive') if doc else None

    async def new_order(self, platform: str, order_item: OrderItem):
        user_id = order_item.user_id
        backend_order_id = order_item.backend_order_id
        order_id = str(backend_order_id) if backend_order_id else order_item.internal_order_id
        await self.collection.update_one({'user_id': user_id}, {'$setOnInsert': {'user_id': user_id}}, upsert=True)
        await self.collection.update_one(
            {'user_id': user_id, f'current_orders.{order_id}': {'$exists': False},
             f'orders_archive.{order_id}': {'$exists': False}},
            {'$set': {f'current_orders.{order_id}': order_item.dict()}},
        )

    async def get_not_accepted_orders(self, user_id: int) -> dict | None:
        doc = await self.collection.find_one({'user_id': user_id}, {'not_accepted_orders': 1})
        return doc.get('not_accepted_orders') if doc else None

    async def add_not_accepted_order(self, order_item: OrderItem):
        user_id = order_item.user_id
        order_id = order_item.internal_order_id
        await self.collection.update_one({'user_id': user_id}, {'$setOnInsert': {'user_id': user_id}}, upsert=True)
        await self.collection.update_one(
            {'user_id': user_id, f'not_accepted_orders.{order_id}': {'$exists': False},
             f'not_accepted_closed.{order_id}': {'$exists': False}},
            {'$set': {f'not_accepted_orders.{order_id}': order_item.dict()}},
        )

    async def remove_not_accepted_order(self, user_id: int, order_id: str):
        await self.collection.update_one(
            {'user_id': user_id},
            {'$unset': {f'not_accepted_orders.{order_id}': ''},
             '$set': {f'not_accepted_closed.{order_id}': True}},
        )

    async def _refund_order(self, user_id: int, order_id: str, amount: float, field: str):
        from core.db.models.transaction_item import TransactionItem
        from core.db.transactions import transactions
        from enums.transaction_type import TransactionType
        from utils.currencies import usd

        path = f'{field}.{order_id}'
        doc = await self.collection.find_one({'user_id': user_id}, {path: 1})
        source = doc.get(field, {}).get(order_id) if doc else None
        if not source:
            return None
        amount = float(usd.money(amount))
        total = float(usd.money(source.get('total_amount', 0)))
        if amount < 0 or amount > total:
            raise ValueError('Refund exceeds order payment')
        if source.get('is_money_returned') and not source.get('refund_state'):
            return None  # Already completed by the legacy code; do not credit twice.
        if source.get('refund_state') == 'done':
            return None
        await self.collection.update_one(
            {'user_id': user_id, path: {'$exists': True},
             f'{path}.is_money_returned': {'$ne': True}, f'{path}.refund_state': {'$exists': False}},
            {'$set': {f'{path}.refund_state': 'crediting', f'{path}.refund_amount_rub': amount}},
        )
        # New models can serialize the absent state as null.
        await self.collection.update_one(
            {'user_id': user_id, path: {'$exists': True},
             f'{path}.is_money_returned': {'$ne': True}, f'{path}.refund_state': None},
            {'$set': {f'{path}.refund_state': 'crediting', f'{path}.refund_amount_rub': amount}},
        )
        doc = await self.collection.find_one({'user_id': user_id}, {path: 1})
        source = doc.get(field, {}).get(order_id) if doc else None
        if not source or source.get('refund_state') not in ('crediting', 'done'):
            return None
        if source.get('refund_amount_rub') != amount:
            raise ValueError('Refund amount changed after claim')
        internal_id = source.get('internal_order_id') or order_id
        operation_id = f'refund:{internal_id}'
        if amount == 0:
            balance_after = await users.get_balance(user_id)
        else:
            receipt = await users.credit_once(user_id, amount, operation_id)
            balance_after = receipt['balance_after']
            await transactions.save_credit_once(TransactionItem(
                user_id=user_id,
                transaction_type=TransactionType.REVERSAL if field == 'not_accepted_orders' else TransactionType.REFUND,
                amount=amount, balance_after=balance_after,
                meta={'internal_order_id': internal_id, 'order_id': order_id},
            ), operation_id)
        await self.collection.update_one(
            {'user_id': user_id, path: {'$exists': True}, f'{path}.refund_amount_rub': amount},
            {'$set': {f'{path}.is_money_returned': True, f'{path}.refund_state': 'done'}},
        )
        return balance_after

    async def cancel_order(self, user_id: int, order_id: str, not_accepted_orders=False, referral_reward=None):
        field = 'not_accepted_orders' if not_accepted_orders else 'current_orders'
        doc = await self.collection.find_one({'user_id': user_id}, {field: 1})
        source = doc.get(field, {}).get(order_id) if doc else None
        if not source:
            return None
        return await self._refund_order(user_id, order_id, source['total_amount'], field)

    async def return_money_for_current_order(self, user_id: int, order_id: str, amount: float) -> float | None:
        return await self._refund_order(user_id, order_id, amount, 'current_orders')

    # не используется
    async def is_first_order(self, user_id: int) -> bool:
        doc = await self.collection.find_one({'user_id': user_id})
        return doc is None

    async def is_order_exist(self, user_id: int, order_id: str, not_accepted_order=False, current_order=False) -> bool:
        field = 'not_accepted_orders' if not_accepted_order else 'current_orders'
        doc = await self.collection.find_one({'user_id': user_id}, {field: 1})
        if not doc:
            return False
        orders_dict = doc.get(field, {})
        return order_id in orders_dict

    async def get_order_info(self, user_id: int, order_id: str, current_orders=False) -> dict | None:
        field = 'current_orders' if current_orders else 'orders_archive'
        doc = await self.collection.find_one({'user_id': user_id}, {field: 1})
        if doc:
            return doc.get(field, {}).get(order_id)
        return None

    async def get_internal_order_id_by_backend_order_id(self, user_id: int, backend_order_id: str) -> str | None:
        order_info = await self.get_order_info(user_id, backend_order_id, current_orders=True)
        if not order_info:
            order_info = await self.get_order_info(user_id, backend_order_id, current_orders=False)
        return order_info.get('internal_order_id') if order_info else None

    async def update_order_status(self, user_id: int, backend_order_id: str, status: OrderStatus):
        print(f"Обновление статуса заказа {backend_order_id} внутри current_orders пользователя")
        # Обновляем в текущих заказах
        doc = await self.collection.find_one_and_update(
            {'user_id': user_id, f'current_orders.{backend_order_id}': {"$exists": True},
             f'current_orders.{backend_order_id}.is_money_returned': {'$ne': True}},
            {"$set": {f'current_orders.{backend_order_id}.order_status': status.value}},
            return_document=True
        )
        # Если в текущих не нашли, ищем в архиве
        if not doc:
            print(f"Заказ {backend_order_id} не найден в current_orders, пробую в orders_archive")
            await self.collection.find_one_and_update(
                {'user_id': user_id, f'orders_archive.{backend_order_id}': {"$exists": True},
                 f'orders_archive.{backend_order_id}.is_money_returned': {'$ne': True}},
                {"$set": {f'orders_archive.{backend_order_id}.order_status': status.value}}
            )

    async def update_active_order(self, backend_order_id: str, order_item: OrderItem):
        doc = await self.collection.find_one_and_update(
            {f'current_orders.{backend_order_id}': {"$exists": True}},
            {"$set": {f'current_orders.{backend_order_id}': order_item.dict()}},
            return_document=True
        )
        if not doc:
            await self.collection.find_one_and_update(
                {f'orders_archive.{backend_order_id}': {"$exists": True}},
                {"$set": {f'orders_archive.{backend_order_id}': order_item.dict()}}
            )

    async def move_orders_to_archive(self, user_id: int, order_id: str):
        # Конвейеры (pipelines) в update_one поддерживаются Motor точно так же
        pipeline = [
            {
                '$set': {
                    'orders_archive': {
                        '$mergeObjects': [
                            {'$ifNull': ['$orders_archive', {}]},
                            {order_id: f"$current_orders.{order_id}"}
                        ]
                    }
                }
            },
            {
                '$unset': [f'current_orders.{order_id}']
            }
        ]
        await self.collection.update_one({'user_id': user_id, f'current_orders.{order_id}': {'$exists': True}}, pipeline)

    async def get_last_internal_order(self, user_id: int):
        doc = await self.collection.find_one({'user_id': user_id}, {'last_internal_order': 1})
        return doc.get('last_internal_order') if doc else None

    async def update_last_internal_order(self, user_id: int, new_order_id: str):
        await self.collection.update_one(
            {'user_id': user_id},
            {"$set": {'last_internal_order': new_order_id}},
            upsert=True
        )


orders = Orders()
