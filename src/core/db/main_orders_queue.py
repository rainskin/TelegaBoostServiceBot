from datetime import datetime
from uuid import uuid4

from pymongo import ReturnDocument

import loader
from core.db.models.order_item import OrderItem
from enums.orders.order_status import OrderStatus
from enums.orders.service_type import ServiceType


class MainOrdersQueue:

    def __init__(self):
        # Используем default_datetime_format, но обращение к коллекции
        # сделаем через свойство, чтобы не упасть при импорте
        self.default_datetime_format = '%d-%m-%Y %H:%M:%S'

    async def init(self):
        await self.collection.create_index('internal_order_id', unique=True)
        await self.collection.create_index('execution_queue_state')

    @property
    def collection(self):
        if loader.db is None:
            raise RuntimeError("Database not initialized. Call await loader.init_db() first.")
        return loader.db['main_orders_queue']

    async def save(self, order_item: OrderItem):
        now = datetime.now().strftime(self.default_datetime_format)
        order_item.creation_date = now
        order_item.updated_at = now

        await self.collection.update_one(
            {'internal_order_id': order_item.internal_order_id},
            {'$set': order_item.dict()},
            upsert=True
        )

    async def update(self, order_item: OrderItem):
        order_item.updated_at = datetime.now().strftime(self.default_datetime_format)
        changes = order_item.dict()
        changes.pop('execution_queue_state', None)
        changes.pop('payment_attempt', None)
        for field in ('provider_submission_state', 'refund_state', 'refund_amount_rub'):
            if changes.get(field) is None:
                changes.pop(field, None)
        changes.pop('payment_started', None)
        await self.collection.update_one(
            {'internal_order_id': order_item.internal_order_id},
            {'$set': changes},
            upsert=True
        )

    async def update_status(self, internal_order_id: str, user_id: int, status: OrderStatus):
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, 'user_id': user_id, 'is_money_returned': {'$ne': True}},
            {'$set': {'order_status': status.value,
                      'updated_at': datetime.now().strftime(self.default_datetime_format)}},
        )

    async def get(self, internal_order_id: str) -> OrderItem | None:
        data = await self.get_document(internal_order_id)
        if data:
            return OrderItem(**data)
        return None

    async def get_document(self, internal_order_id: str) -> dict | None:
        """Return the saved queue document without Mongo's technical identifier."""
        data = await self.collection.find_one({'internal_order_id': internal_order_id})
        if data:
            data.pop('_id', None)
        return data

    async def claim_payment(self, internal_order_id: str, user_id: int):
        payment_attempt = uuid4().hex
        identity = {'internal_order_id': internal_order_id, 'user_id': user_id,
                    'deleted': {'$ne': True}, 'backend_order_id': None,
                    'provider_submission_state': None}
        doc = await self.collection.find_one_and_update(
            {**identity, 'order_status': OrderStatus.UNPAID.value},
            {'$set': {'order_status': OrderStatus.AWAITING.value, 'payment_started': True,
                      'payment_attempt': payment_attempt}},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            # Adopt payments started by older versions before this field existed.
            await self.collection.update_one(
                {**identity, 'order_status': OrderStatus.AWAITING.value,
                 'payment_started': True, 'payment_attempt': None},
                {'$set': {'payment_attempt': payment_attempt}},
            )
            doc = await self.collection.find_one({
                **identity,
                'order_status': OrderStatus.AWAITING.value, 'payment_started': True,
            })
        if doc:
            doc.pop('_id', None)
        return OrderItem(**doc) if doc else None

    async def complete_payment(self, internal_order_id: str, user_id: int, payment_attempt: str):
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, 'user_id': user_id,
             'order_status': OrderStatus.AWAITING.value, 'payment_started': True,
             'payment_attempt': payment_attempt, 'deleted': {'$ne': True},
             'backend_order_id': None, 'provider_submission_state': None},
            {'$set': {'order_status': OrderStatus.PAID.value, 'payment_started': False}},
        )

    async def rollback_payment(self, internal_order_id: str, user_id: int, payment_attempt: str):
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, 'user_id': user_id,
             'order_status': OrderStatus.AWAITING.value, 'payment_started': True,
             'payment_attempt': payment_attempt, 'backend_order_id': None,
             'provider_submission_state': None},
            {'$set': {'order_status': OrderStatus.UNPAID.value, 'payment_started': False,
                      'payment_attempt': None}},
        )

    async def publish_for_execution(self, internal_order_id: str, stage: str):
        if stage == 'queued':
            query = {'order_status': OrderStatus.PAID.value, 'execution_queue_state': None,
                     'deleted': {'$ne': True}}
        else:
            query = {'execution_queue_state': {'$nin': ['closed', 'execution']},
                     'order_status': {'$ne': OrderStatus.UNPAID.value}}
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, **query},
            {'$set': {'execution_queue_state': stage}},
        )

    async def close_execution_queue(self, internal_order_id: str):
        await self.collection.update_one(
            {'internal_order_id': internal_order_id},
            {'$set': {'execution_queue_state': 'closed'}},
        )

    async def get_execution_queue(self, stage: str) -> dict:
        cursor = self.collection.find({'execution_queue_state': stage})
        return {doc['internal_order_id']: {key: value for key, value in doc.items() if key != '_id'}
                async for doc in cursor}

    async def mark_pending(self, internal_order_id: str):
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, 'order_status': OrderStatus.PAID.value,
             'deleted': {'$ne': True}},
            {'$set': {'order_status': OrderStatus.PENDING.value}},
        )

    async def claim_cancellation(self, internal_order_id: str, user_id: int):
        return await self.collection.find_one_and_update(
            {'internal_order_id': internal_order_id, 'user_id': user_id,
             'order_status': {'$in': [OrderStatus.PAID.value, OrderStatus.PENDING.value, OrderStatus.FAIL.value,
                                      OrderStatus.CANCELED.value]},
             'backend_order_id': None,
             'is_money_returned': {'$ne': True},
             'provider_submission_state': {'$nin': ['in_flight', 'unknown', 'succeeded']},
             '$or': [{'service_type': {'$ne': ServiceType.TG_STARS.value}},
                     {'provider_submission_state': {'$ne': 'rejected'}},
                     {'provider_error_message': {'$in': ['Not enough balance', 'No Telegram users found']}}]},
            {'$set': {'order_status': OrderStatus.CANCELED.value, 'refund_state': 'crediting'}},
            return_document=ReturnDocument.AFTER,
        )

    async def claim_provider_submission(self, internal_order_id: str, retry_rejection: str | None = None):
        eligible_states = [{'provider_submission_state': {'$nin': ['in_flight', 'unknown', 'succeeded', 'rejected']}}]
        if retry_rejection:
            eligible_states.append({'provider_submission_state': 'rejected',
                                    'provider_error_message': retry_rejection})
        return await self.collection.find_one_and_update(
            {'internal_order_id': internal_order_id, 'deleted': {'$ne': True},
             'is_money_returned': {'$ne': True},
             'backend_order_id': None, 'execution_queue_state': {'$ne': 'closed'},
             'order_status': {'$in': [OrderStatus.PAID.value, OrderStatus.PENDING.value]},
             '$or': eligible_states},
            {'$set': {'provider_submission_state': 'in_flight'}},
            return_document=ReturnDocument.AFTER,
        )

    async def set_provider_submission(self, internal_order_id: str, state: str, error_message=None,
                                      order_status=None, http_status=None, backend_order_id=None):
        changes = {'provider_submission_state': state, 'provider_error_message': error_message}
        if order_status is not None:
            changes['order_status'] = order_status
        if http_status is not None:
            changes['provider_http_status'] = http_status
        if backend_order_id is not None:
            changes['backend_order_id'] = backend_order_id
        await self.collection.update_one(
            {'internal_order_id': internal_order_id, 'provider_submission_state': 'in_flight'},
            {'$set': changes},
        )

    async def get_awaiting_payments(self):
        cursor = self.collection.find({'order_status': OrderStatus.AWAITING.value, 'payment_started': True,
                                       'backend_order_id': None, 'provider_submission_state': None})
        return [OrderItem(**{key: value for key, value in doc.items() if key != '_id'}) async for doc in cursor]

    async def get_pending_cancellations(self):
        cursor = self.collection.find({'order_status': OrderStatus.CANCELED.value,
                                       'refund_state': 'crediting', 'is_money_returned': {'$ne': True}})
        return [OrderItem(**{key: value for key, value in doc.items() if key != '_id'}) async for doc in cursor]

    async def get_page(self, page: int, page_size: int) -> tuple[list[OrderItem], int]:
        """Return every order page, newest first by the actual creation date."""
        page = max(page, 1)
        pipeline = [
            {'$addFields': {'_creation_date_for_sort': {'$dateFromString': {
                'dateString': '$creation_date', 'format': '%d-%m-%Y %H:%M:%S',
                'onError': None, 'onNull': None,
            }}}},
            {'$sort': {'_creation_date_for_sort': -1, 'internal_order_id': -1}},
            {'$skip': (page - 1) * page_size},
            {'$limit': page_size},
            {'$project': {'_id': 0, '_creation_date_for_sort': 0}},
        ]
        documents = await self.collection.aggregate(pipeline).to_list(length=page_size)
        total = await self.collection.count_documents({})
        for document in documents:
            document.pop('_id', None)
        return [OrderItem(**document) for document in documents], total

    async def delete(self, internal_order_id: str, user_id: int | None = None):
        query = {'internal_order_id': internal_order_id, 'order_status': OrderStatus.UNPAID.value,
                 'payment_started': {'$ne': True}, 'deleted': {'$ne': True}}
        if user_id is not None:
            query['user_id'] = user_id
        doc = await self.collection.find_one_and_update(
            query,
            {'$set': {'deleted': True, 'updated_at': datetime.now().strftime(self.default_datetime_format)}},
            return_document=ReturnDocument.AFTER,
        )
        return doc is not None

    async def deleted(self, internal_order_id: str) -> bool:
        doc = await self.collection.find_one({'internal_order_id': internal_order_id})
        return doc.get('deleted', False) if doc else False

    async def get_status(self, internal_order_id: str) -> OrderStatus:
        doc = await self.collection.find_one({'internal_order_id': internal_order_id})
        status = doc.get('order_status', 'unpaid') if doc else 'unpaid'
        return OrderStatus(status)

    async def get_paid_orders(self) -> list[OrderItem]:
        paid_orders = []
        # В Motor .find() возвращает асинхронный курсор
        cursor = self.collection.find({'order_status': OrderStatus.PAID.value})

        async for data in cursor:
            data.pop('_id', None)
            paid_orders.append(OrderItem(**data))

        return paid_orders


# Создаем экземпляр
orders_queue = MainOrdersQueue()
