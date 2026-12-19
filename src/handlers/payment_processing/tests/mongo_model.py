"""Bounded Mongo model shared by payment replay and order funding tests.

Only the operators used by these tests are supported. This is not a MongoDB
replacement; assertions about money remain in the scenario tests.
"""

import asyncio
from copy import deepcopy
from types import SimpleNamespace


def _get_path(document, path):
    value = document
    for part in path.split('.'):
        if not isinstance(value, dict) or part not in value:
            return None, False
        value = value[part]
    return value, True


def _set_path(document, path, value):
    parts = path.split('.')
    target = document
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value


def _unset_path(document, path):
    parts = path.split('.')
    target = document
    for part in parts[:-1]:
        target = target.get(part)
        if not isinstance(target, dict):
            return
    target.pop(parts[-1], None)


def _matches(document, query):
    for path, expected in query.items():
        if path == '$or':
            if not any(_matches(document, clause) for clause in expected):
                return False
            continue
        value, exists = _get_path(document, path)
        if isinstance(expected, dict):
            for operator, operand in expected.items():
                if operator == '$exists':
                    matches = exists == operand
                elif operator == '$in':
                    matches = exists and value in operand
                elif operator == '$nin':
                    matches = not exists or value not in operand
                elif operator == '$ne':
                    matches = not exists or value != operand
                elif operator == '$gte':
                    matches = exists and value is not None and value >= operand
                else:
                    raise AssertionError(f'Unsupported query operator: {operator}')
                if not matches:
                    return False
        elif value != expected:
            return False
    return True


def _project(document, projection):
    if not projection:
        return deepcopy(document)
    result = {}
    for path, include in projection.items():
        if not include:
            continue
        value, exists = _get_path(document, path)
        if exists:
            _set_path(result, path, deepcopy(value))
    return result


def _expression(document, value):
    if isinstance(value, str) and value.startswith('$'):
        return _get_path(document, value[1:])[0]
    if isinstance(value, list):
        return [_expression(document, item) for item in value]
    if isinstance(value, dict):
        if '$ifNull' in value:
            candidate, fallback = [_expression(document, item) for item in value['$ifNull']]
            return fallback if candidate is None else candidate
        if '$add' in value:
            return sum(_expression(document, item) for item in value['$add'])
        if '$subtract' in value:
            left, right = [_expression(document, item) for item in value['$subtract']]
            return left - right
        if '$round' in value:
            number, places = [_expression(document, item) for item in value['$round']]
            return round(number, places)
        if '$mergeObjects' in value:
            result = {}
            for item in value['$mergeObjects']:
                result.update(_expression(document, item) or {})
            return result
        return {key: _expression(document, item) for key, item in value.items()}
    return value


class MemoryCollection:
    """Minimal durable collection; its lock models one atomic Mongo operation."""

    def __init__(self, documents=()):
        self.documents = deepcopy(list(documents))
        self.lock = asyncio.Lock()
        self.indexes = []
        self.calls: list[str] = []
        self.operations: list[tuple] = []
        self.fail_at: int | None = None
        self.fail_phase: str | None = None
        self.operation_barrier: asyncio.Barrier | None = None
        self.fail_next_upsert = False

    def _start(self, operation):
        self.calls.append(operation)
        point = len(self.calls)
        if self.fail_at == point and self.fail_phase == 'before':
            self.fail_at = None
            raise SimulatedCrash(f'before {operation}')
        return point

    def _finish(self, point, operation):
        if self.fail_at == point and self.fail_phase == 'after':
            self.fail_at = None
            raise SimulatedCrash(f'after {operation}')

    async def find_one(self, query, projection=None):
        point = self._start('find_one')
        async with self.lock:
            found = next((doc for doc in self.documents if _matches(doc, query)), None)
            result = _project(found, projection) if found is not None else None
        self._finish(point, 'find_one')
        return result

    def find(self, query=None, projection=None):
        async def iterate():
            async with self.lock:
                matches = [_project(doc, projection) for doc in self.documents if _matches(doc, query or {})]
            for document in matches:
                yield document
        return iterate()

    async def find_one_and_update(self, query, update, return_document=None, upsert=False):
        if self.operation_barrier is not None:
            await self.operation_barrier.wait()
        point = self._start('find_one_and_update')
        self.operations.append(('find_one_and_update', deepcopy(query), deepcopy(update)))
        async with self.lock:
            found = next((doc for doc in self.documents if _matches(doc, query)), None)
            inserted = False
            if found is None and upsert:
                found = {}
                for path, value in query.items():
                    if not path.startswith('$') and not isinstance(value, dict):
                        _set_path(found, path, deepcopy(value))
                self.documents.append(found)
                inserted = True
            if found is None:
                result = None
            elif isinstance(update, list):
                for stage in update:
                    values = {path: _expression(found, expression)
                              for path, expression in stage['$set'].items()}
                    for path, value in values.items():
                        _set_path(found, path, value)
                result = deepcopy(found)
            else:
                if inserted:
                    for path, value in update.get('$setOnInsert', {}).items():
                        _set_path(found, path, deepcopy(value))
                for path, increment in update.get('$inc', {}).items():
                    value, exists = _get_path(found, path)
                    _set_path(found, path, (value if exists else 0) + increment)
                for path, value in update.get('$set', {}).items():
                    _set_path(found, path, deepcopy(value))
                result = deepcopy(found)
        self._finish(point, 'find_one_and_update')
        return result

    async def update_one(self, query, update, upsert=False):
        point = self._start('update_one')
        self.operations.append(('update_one', deepcopy(query), deepcopy(update), upsert))
        async with self.lock:
            found = next((doc for doc in self.documents if _matches(doc, query)), None)
            inserted = False
            if found is None and upsert:
                if self.fail_next_upsert and '$setOnInsert' in update:
                    self.fail_next_upsert = False
                    raise RuntimeError('injected transaction-log outage')
                found = {}
                for path, value in query.items():
                    if not path.startswith('$') and not isinstance(value, dict):
                        _set_path(found, path, deepcopy(value))
                self.documents.append(found)
                inserted = True
            if found is not None:
                if isinstance(update, list):
                    for stage in update:
                        if '$set' in stage:
                            values = {path: _expression(found, expression) for path, expression in stage['$set'].items()}
                            for path, value in values.items():
                                _set_path(found, path, value)
                        elif '$unset' in stage:
                            for path in stage['$unset']:
                                _unset_path(found, path)
                        else:
                            raise AssertionError(f'Unsupported pipeline stage: {stage}')
                else:
                    if inserted:
                        for path, value in update.get('$setOnInsert', {}).items():
                            _set_path(found, path, deepcopy(value))
                    for path, value in update.get('$set', {}).items():
                        _set_path(found, path, deepcopy(value))
                    for path, value in update.get('$addToSet', {}).items():
                        entries, exists = _get_path(found, path)
                        entries = list(entries) if exists else []
                        if value not in entries:
                            entries.append(deepcopy(value))
                        _set_path(found, path, entries)
                    for path in update.get('$unset', {}):
                        _unset_path(found, path)
            result = SimpleNamespace(upserted_id='inserted' if inserted else None)
        self._finish(point, 'update_one')
        return result

    async def create_index(self, key, unique=False, sparse=False):
        self.indexes.append((key, unique, sparse))


class SimulatedCrash(RuntimeError):
    pass
