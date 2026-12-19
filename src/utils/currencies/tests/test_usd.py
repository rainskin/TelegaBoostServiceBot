from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from utils.currencies import usd, usdt


def test_recharge_quote_preserves_invoice_credit_and_conversion():
    quote = usd.build_recharge_quote('10', 'USD', '98', 5, 500)
    assert quote == {
        'input_currency': 'USD', 'input_amount': 10.0, 'conversion_rate': '98',
        'invoice_amount_rub': 980.0, 'credited_amount_rub': 931.0,
        'credited_amount_display': 9.5,
    }


def test_rounding_minimum_and_small_tariff():
    assert usd.money('1.005') == Decimal('1.01')
    assert usd.minimum_from_rub(500, 98) == Decimal('5.11')
    with pytest.raises(ValueError):
        usd.build_recharge_quote('5.10', 'USD', 98, 0, 500)
    assert usd.build_recharge_quote('5.11', 'USD', 98, 0, 500)['invoice_amount_rub'] == 500.78
    assert usd.tariff_from_rub('0.01', 98) == '0.01'
    assert usd.tariff_from_rub('37732.1119', 100) == '377.33'
    assert usd.tariff_from_rub('377.325', 1) == '377.33'


def test_usdt_is_not_an_available_deposit_currency():
    with pytest.raises(ValueError, match='Invalid recharge quote'):
        usd.build_recharge_quote(10, 'USDT', 98, 0)


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-Infinity', 'bad', None, '1e99'])
def test_invalid_input_is_rejected(value):
    with pytest.raises(ValueError):
        usd.build_recharge_quote(value, 'USD', 98, 0)


@pytest.mark.parametrize('commission', [-1, 100, 101, 'NaN'])
def test_invalid_commission_is_rejected(commission):
    with pytest.raises(ValueError):
        usd.build_recharge_quote(10, 'USD', 98, commission)


@pytest.mark.asyncio
async def test_override_is_final_and_does_not_need_api(monkeypatch):
    monkeypatch.setattr(usd.admin, 'get_exchange_rates', AsyncMock(return_value={
        'usd_to_rub_rate_override': 95, 'usd_rate_margin_rub': 2,
    }))
    base = AsyncMock(side_effect=AssertionError('Override must bypass API'))
    monkeypatch.setattr(usdt, 'to_rub_rate', base)
    assert await usd.to_rub_rate() == Decimal(95)
    base.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_margin_and_invalid_effective_rate(monkeypatch):
    settings = {'usd_rate_margin_rub': 2}
    monkeypatch.setattr(usd.admin, 'get_exchange_rates', AsyncMock(return_value=settings))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value=100))
    assert await usd.to_rub_rate() == Decimal(98)
    settings['usd_rate_margin_rub'] = 100
    with pytest.raises(usd.RateUnavailable):
        await usd.to_rub_rate()
    settings['usd_to_rub_rate_override'] = 0
    with pytest.raises(usd.RateUnavailable):
        await usd.to_rub_rate()


@pytest.mark.asyncio
@pytest.mark.parametrize('hours, expected', [(2, 100.0), (25, None)])
async def test_failed_refresh_preserves_last_good_with_age_limit(monkeypatch, hours, expected):
    settings = {
        'usdt_to_rub_rate': 100,
        'updated_at': (datetime.now() - timedelta(hours=hours)).strftime(usdt.admin.default_datetime_format),
        'update_interval_in_seconds': 3600,
    }
    monkeypatch.setattr(usdt.admin, 'get_exchange_rates', AsyncMock(return_value=settings))
    monkeypatch.setattr(usdt, 'get_actual_usdt_price', AsyncMock(return_value=None))
    update = AsyncMock()
    monkeypatch.setattr(usdt.admin, 'update_exchange_rates', update)
    assert await usdt.to_rub_rate() == expected
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_fresh_cache_and_refresh_do_not_use_usd_override(monkeypatch):
    settings = {'usdt_to_rub_rate': 100, 'usd_to_rub_rate_override': 50,
                'updated_at': datetime.now().strftime(usdt.admin.default_datetime_format)}
    monkeypatch.setattr(usdt.admin, 'get_exchange_rates', AsyncMock(return_value=settings))
    fetch = AsyncMock(return_value=101)
    monkeypatch.setattr(usdt, 'get_actual_usdt_price', fetch)
    update = AsyncMock()
    monkeypatch.setattr(usdt.admin, 'update_exchange_rates', update)
    assert await usdt.to_rub_rate() == 100
    fetch.assert_not_awaited()
    settings['updated_at'] = 'malformed'
    assert await usdt.to_rub_rate() == 101
    update.assert_awaited_once_with(101.0)


@pytest.mark.asyncio
async def test_unavailable_display_is_explicit_rub(monkeypatch):
    monkeypatch.setattr(usd.users, 'get_user_currency', AsyncMock(return_value='USD'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(side_effect=usd.RateUnavailable()))
    assert await usd.display_context(42) == ('RUB', Decimal(1))
