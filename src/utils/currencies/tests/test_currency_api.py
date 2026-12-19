from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from utils import currency_api


class AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize('payload,expected', [
    ({'tether': {'rub': 100}}, 100), ({'tether': None}, None), ([], None), ({}, None),
])
async def test_coingecko_protocol_timeout_and_malformed_payload(monkeypatch, payload, expected):
    response = SimpleNamespace(raise_for_status=lambda: None, json=AsyncMock(return_value=payload))
    captured = {}

    def get(url, params):
        captured.update(url=url, params=params)
        return AsyncContext(response)

    def session(timeout):
        assert timeout.total == 10
        return AsyncContext(SimpleNamespace(get=get))

    monkeypatch.setattr(currency_api.aiohttp, 'ClientSession', session)
    assert await currency_api.get_actual_usdt_price() == expected
    assert captured['params']['ids'] == 'tether'
    assert captured['params']['vs_currencies'] == 'rub'


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [TimeoutError(), aiohttp.ClientConnectionError()])
async def test_coingecko_failure_returns_no_quote(monkeypatch, error):
    def session(**kwargs):
        raise error

    monkeypatch.setattr(currency_api.aiohttp, 'ClientSession', session)
    assert await currency_api.get_actual_usdt_price() is None
