"""Isolate test collection before handlers import loader/configuration."""
import os

import envparse
import pytest

# core.env constructs Env('.env') at import time. Never read the working file.
envparse.env.read_envfile = lambda *args, **kwargs: None

_test_settings = {
    'DEBUG': 'true',
    'BOT_TOKEN': '123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk',
    'TEST_BOT_TOKEN': '123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk',
    'BOT_URL': 'https://t.me/isolated_test_bot',
    'MONGO_URL': 'mongodb://127.0.0.1:1',
    'MONGO_DB_NAME': 'isolated_tests',
    'TEST_MONGO_DB_NAME': 'isolated_tests',
    'API_TOKEN': 'test', 'BASE_URL': 'https://example.test/?action=',
    'TG_STARS_API_KEY': 'test', 'TG_STARS_API_BASE_URL': 'https://example.test/',
    'ADMIN_ID': '1', 'SUPPORT_BOT_URL': 'https://t.me/isolated_support_bot',
    'COINGECKO_API_KEY': 'test', 'SWORK_API_KEY': 'test', 'SWORK_SHOP_ID': 'test',
    'SWORK_API_URL': 'https://example.test/', 'DOMAIN_BASE_URL': 'https://example.test',
    'DOMAIN_API_KEY': 'test', 'AAIO_MERCHANT_ID': 'test',
    'AAIO_SECRET_KEY1': 'test', 'AAIO_API_KEY': 'test',
    'YOOKASSA_API_KEY': 'test', 'SHOP_ID': '1',
}
os.environ.update(_test_settings)


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch):
    import aiohttp
    import requests

    def forbidden(*args, **kwargs):
        raise AssertionError('Real network is prohibited in tests')

    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(aiohttp.ClientSession, '_request', forbidden)
