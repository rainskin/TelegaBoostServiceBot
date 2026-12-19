"""Independent Decimal checks for currency, order, Stars and referral economics."""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from busines_logic import balance_recharge
from busines_logic.process_orders import tg_stars_order
from handlers.admin_panel import give_balance_to_user as manual
from handlers.buy_stars import st3_username_selection
from handlers.new_order import st2_quantity_selection
from handlers.payment_processing import from_card
from handlers.select_service import callbacks_services
from utils import api
from utils.currencies import telegram_stars, usd, usdt

CENT = Decimal('0.01')


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [None, {'balance': '100'}, {'balance': '100', 'currency': 'USD'},
                                      {'balance': 'NaN', 'currency': 'RUB'},
                                      {'balance': '-1', 'currency': 'RUB'}])
async def test_provider_balance_must_be_valid_rubles(monkeypatch, response):
    monkeypatch.setattr(api, 'make_request', AsyncMock(return_value=response))
    with pytest.raises(ValueError):
        await api.get_account_balance()


@pytest.mark.asyncio
async def test_provider_ruble_balance_is_not_rounded_up(monkeypatch):
    monkeypatch.setattr(api, 'make_request', AsyncMock(return_value={'balance': '10.009', 'currency': 'RUB'}))
    assert await api.get_account_balance() == 10.0


def oracle_money(value, rounding=ROUND_HALF_UP):
    return Decimal(value).quantize(CENT, rounding=rounding)


@pytest.mark.parametrize('rate', ['0.01', '0.1', '80.78', '98.765', '100', '123.456'])
@pytest.mark.parametrize('price_rub', ['0.01', '0.49', '0.50', '1.00', '1.49', '98.00', '1000.01'])
def test_displayed_usd_order_price_covers_canonical_rubles(rate, price_rub):
    """A displayed sell price must be enough to buy back with a fee-free top-up."""
    price = Decimal(price_rub)
    fx = Decimal(rate)
    expected_display = (price / fx).quantize(CENT, rounding=ROUND_CEILING)

    displayed = Decimal(usd.tariff_from_rub(price_rub, rate))
    top_up = usd.build_recharge_quote(displayed, 'USD', rate, 0)

    assert displayed == expected_display
    assert displayed > 0
    assert Decimal(str(top_up['invoice_amount_rub'])) >= price


@pytest.mark.parametrize('amount,rate,commission', [
    ('1.005', '80.78', '0'),
    ('10.994', '98.765', '5'),
    ('0.015', '100.005', '12.5'),
    ('1000000.005', '0.5', '99.49'),
])
def test_recharge_quote_matches_independent_decimal_oracle(amount, rate, commission):
    entered = oracle_money(Decimal(amount))
    fx = Decimal(rate)
    fee = Decimal(commission)
    expected_invoice = oracle_money(entered * fx)
    expected_credit = oracle_money(expected_invoice * (Decimal(1) - fee / 100), ROUND_FLOOR)
    expected_display = oracle_money(expected_credit / fx)

    quote = usd.build_recharge_quote(amount, 'USD', rate, commission)

    assert Decimal(str(quote['input_amount'])) == entered
    assert Decimal(str(quote['invoice_amount_rub'])) == expected_invoice
    assert Decimal(str(quote['credited_amount_rub'])) == expected_credit
    assert Decimal(str(quote['credited_amount_display'])) == expected_display


def test_split_recharge_cannot_round_away_commission():
    quote = usd.build_recharge_quote('0.03', 'RUB', 1, '10')
    assert Decimal(str(quote['credited_amount_rub'])) == Decimal('0.02')
    assert 10 * Decimal(str(quote['credited_amount_rub'])) <= Decimal('0.27')
    with pytest.raises(ValueError):
        usd.build_recharge_quote('0.01', 'RUB', 1, '10')


@pytest.mark.parametrize('value,expected', [
    ('0.004', Decimal('0.00')),
    ('0.005', Decimal('0.01')),
    ('1.004', Decimal('1.00')),
    ('1.005', Decimal('1.01')),
    ('999999999999.994', Decimal('999999999999.99')),
    ('999999999999.995', Decimal('1000000000000.00')),
])
def test_amount_quantization_boundaries(value, expected):
    assert usd.money(value) == expected


@pytest.mark.parametrize('rate', ['0.01', '0.1', '80.78', '98', '100.005'])
@pytest.mark.parametrize('minimum_rub', ['0.01', '0.49', '500.00'])
def test_displayed_minimum_rounds_up_and_meets_rub_minimum(rate, minimum_rub):
    minimum = Decimal(minimum_rub)
    fx = Decimal(rate)
    expected = (minimum / fx).quantize(CENT, rounding=ROUND_CEILING)

    displayed_minimum = usd.minimum_from_rub(minimum, fx)
    quote = usd.build_recharge_quote(displayed_minimum, 'USD', fx, 0, minimum)

    assert displayed_minimum == expected
    assert Decimal(str(quote['invoice_amount_rub'])) >= minimum


@pytest.mark.parametrize('value', [
    'NaN', 'sNaN', 'Infinity', '-Infinity', '1e12 + 1',
    '1000000000000.01', None, True, object(),
])
def test_decimal_amount_rejects_adversarial_types_and_out_of_range_values(value):
    with pytest.raises(ValueError):
        usd.decimal_amount(value)


@pytest.mark.parametrize('amount,rate,commission', [
    ('1', '0', 0), ('1', '-1', 0), ('1', 'NaN', 0),
    ('1', 'Infinity', 0), ('1', None, 0), ('1', '98', 'NaN'),
    ('1', '98', 'Infinity'), ('1', '98', '-0.01'), ('1', '98', '100'),
    ('1', '98', True), ('1e-100', '98', 0),
])
def test_recharge_quote_rejects_invalid_rates_amounts_and_fees(amount, rate, commission):
    with pytest.raises(ValueError):
        usd.build_recharge_quote(amount, 'USD', rate, commission)


@pytest.mark.asyncio
async def test_auto_rate_fails_closed_for_invalid_base_and_margin(monkeypatch):
    settings: dict[str, object] = {'usd_rate_margin_rub': 2}
    monkeypatch.setattr(usd.admin, 'get_exchange_rates', AsyncMock(return_value=settings))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value='not-a-rate'))
    with pytest.raises(usd.RateUnavailable):
        await usd.to_rub_rate()

    settings['usd_to_rub_rate_override'] = None
    settings['usd_rate_margin_rub'] = 'Infinity'
    with pytest.raises(usd.RateUnavailable):
        await usd.to_rub_rate()


@pytest.mark.asyncio
@pytest.mark.parametrize('override', [0, -1, 'NaN', 'Infinity', 'not-a-rate', True])
async def test_invalid_final_fx_overrides_are_unavailable_without_api(monkeypatch, override):
    monkeypatch.setattr(usd.admin, 'get_exchange_rates', AsyncMock(return_value={
        'usd_to_rub_rate_override': override,
    }))
    base = AsyncMock(side_effect=AssertionError('Invalid override must not fall back to API'))
    monkeypatch.setattr(usdt, 'to_rub_rate', base)

    with pytest.raises(usd.RateUnavailable):
        await usd.to_rub_rate()
    base.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('base,expected', [
    (None, None), ('NaN', None), ('Infinity', None), (-1, None), (100, 100.0),
])
async def test_base_rate_cache_rejects_bad_values_and_preserves_last_good(monkeypatch, base, expected):
    from datetime import datetime, timedelta

    settings = {
        'usdt_to_rub_rate': base,
        'updated_at': (datetime.now() - timedelta(hours=2)).strftime(usdt.admin.default_datetime_format),
        'update_interval_in_seconds': 3600,
    }
    monkeypatch.setattr(usdt.admin, 'get_exchange_rates', AsyncMock(return_value=settings))
    monkeypatch.setattr(usdt, 'get_actual_usdt_price', AsyncMock(return_value=None))
    update = AsyncMock()
    monkeypatch.setattr(usdt.admin, 'update_exchange_rates', update)

    assert await usdt.to_rub_rate() == expected
    update.assert_not_awaited()


@pytest.mark.asyncio
async def test_usd_display_falls_back_to_rub_for_malformed_base_rate(monkeypatch):
    monkeypatch.setattr(usd.users, 'get_user_currency', AsyncMock(return_value='USD'))
    monkeypatch.setattr(usd.admin, 'get_exchange_rates', AsyncMock(return_value={'usd_rate_margin_rub': 2}))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value='not-a-rate'))

    assert await usd.display_context(42) == ('RUB', Decimal(1))


@pytest.mark.asyncio
async def test_manual_usd_deposit_uses_current_quote_and_credits_rub_without_topup_fee(monkeypatch):
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(return_value=Decimal('80.78')))
    # The earlier currency-selection value is stale; the quote locks the rate at amount entry.
    state = AsyncMock()
    state.get_data.return_value = {
        'target_user': {'id': 42}, 'input_currency': 'USD', 'conversion_rate': '75',
    }
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=1), text='12.34',
        answer=AsyncMock(return_value=SimpleNamespace(message_id=123)),
    )

    await manual.take_balance_amount(msg, state)

    stored = state.update_data.call_args_list[0].kwargs
    expected_rub = oracle_money(oracle_money(Decimal('12.34')) * Decimal('80.78'))
    assert stored['quote']['conversion_rate'] == '80.78'
    assert Decimal(str(stored['amount'])) == expected_rub
    assert Decimal(str(stored['quote']['credited_amount_rub'])) == expected_rub
    assert stored['quote']['input_currency'] == 'USD'
    assert stored['quote']['credited_amount_display'] == stored['quote']['input_amount']


@pytest.mark.asyncio
async def test_manual_usd_confirmation_uses_saved_rub_credit_after_fx_changes(monkeypatch):
    quote = usd.build_recharge_quote('10', 'USD', '98', 0)
    monkeypatch.setattr(manual, '_is_admin', AsyncMock(return_value=True))
    monkeypatch.setattr(manual.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(side_effect=AssertionError('Quote is already locked')))
    apply = AsyncMock(return_value=(quote['credited_amount_rub'], False))
    monkeypatch.setattr(balance_recharge, 'apply_manual_deposit', apply)
    monkeypatch.setattr(manual, 'notification_to_user', AsyncMock())
    monkeypatch.setattr(manual, 'safe_delete_callback_message', AsyncMock())
    state = AsyncMock()
    state.get_data.return_value = {
        'confirmation_message_id': 123, 'target_user': {'id': 42},
        'amount': quote['credited_amount_rub'], 'operation_id': 'manual-economics',
        'quote': quote,
    }
    query = SimpleNamespace(
        data=manual.ADMIN_CONFIRM_DEPOSIT_CALLBACK,
        from_user=SimpleNamespace(id=1), answer=AsyncMock(),
        message=SimpleNamespace(message_id=123, answer=AsyncMock()),
    )

    await manual.confirm_balance_deposit(query, state)

    apply.assert_awaited_once_with(
        admin_id=1, target_user={'id': 42}, amount=980.0,
        operation_id='manual-economics', quote=quote,
    )


@pytest.mark.asyncio
async def test_saved_usd_quote_is_used_after_fx_changes(monkeypatch):
    quote = usd.build_recharge_quote('10.00', 'USD', '98.765', 5)
    data = {
        **quote,
        'payment_purpose': 'balance_recharge', 'payment_message_id': 100, 'quote_token': 'frozen-quote',
    }
    monkeypatch.setattr(from_card.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(from_card.storage, 'get_data', AsyncMock(return_value=data))
    monkeypatch.setattr(from_card.storage, 'delete_data', AsyncMock())
    monkeypatch.setattr(from_card, 'get_internal_order_id', AsyncMock(return_value='42_N009'))
    payment_url = AsyncMock(return_value='https://example.test/pay/frozen-quote')
    monkeypatch.setattr(from_card.payment_url, 'get', payment_url)
    save = AsyncMock()
    monkeypatch.setattr(from_card.admin, 'save_payment', save)
    # The payment creation must use the saved RUB invoice without reading live FX again.
    monkeypatch.setattr(usd, 'to_rub_rate', AsyncMock(side_effect=AssertionError('FX quote must be frozen')))
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=42), data='payment_method_card', answer=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=42), message_id=100, answer=AsyncMock(), delete=AsyncMock()),
    )

    await from_card.create_card_payment(query, AsyncMock())

    payment_url.assert_awaited_once_with(42, 'SW42_N009', quote['invoice_amount_rub'])
    payment = save.call_args.args[1]
    assert payment['amount_original'] == quote['invoice_amount_rub']
    assert payment['amount_rub'] == quote['credited_amount_rub']
    assert usd.quote_fields(payment) == quote


@pytest.mark.asyncio
async def test_order_commission_rounding_and_quantity_scale(monkeypatch):
    monkeypatch.setattr(
        callbacks_services.db.admin, 'get_commission_percentage', AsyncMock(return_value=12.5)
    )
    rate = await callbacks_services.get_rate_with_commission(377, 'svc')
    assert rate == 424.13  # Commission-bearing tariff is rounded upward to cents.

    total = st2_quantity_selection.get_amount_by_rate_and_quantity(
        rate, 501,  # type: ignore[arg-type]
    )
    cost = st2_quantity_selection.get_amount_by_rate_and_quantity(377, 501)
    assert total == 212.49
    assert cost == 188.88
    assert round(total - cost, 2) == 23.61

    # A low positive tariff retains its configured markup after upward cent rounding.
    monkeypatch.setattr(
        callbacks_services.db.admin, 'get_commission_percentage', AsyncMock(return_value=10)
    )
    small_rate = await callbacks_services.get_rate_with_commission(1, 'small')
    assert small_rate == 1.10


def test_subscription_quantity_reserves_the_maximum_provider_cost():
    posts, minimum_views, maximum_views = 3, 100, 200

    reserved_quantity = st2_quantity_selection.calculate_subscription_quantity(
        posts, minimum_views, maximum_views,
    )
    worst_case_quantity = posts * maximum_views

    assert worst_case_quantity == 600
    assert reserved_quantity == worst_case_quantity


@pytest.mark.asyncio
async def test_stars_sale_price_preserves_fractional_rubles_from_admin_range(monkeypatch):
    monkeypatch.setattr(
        tg_stars_order.admin, 'get_tg_stars_price_ranges_in_rub',
        AsyncMock(return_value=[(1, 1.25), (100, 1.10)]),
    )

    price = await tg_stars_order.calculate_price_rub(99)

    assert Decimal(str(price)) == Decimal('123.75')


def test_buy_stars_cost_profit_and_provider_fee_reconcile_with_decimal_oracle():
    stars = 100
    total_price = Decimal('250.00')
    rate = Decimal(100)
    payment_fee = Decimal('0.16')
    net_revenue = total_price * (Decimal(1) - payment_fee)
    cost = Decimal(stars) * Decimal('0.015') * rate
    expected_profit = net_revenue - cost

    actual_profit = Decimal(str(st3_username_selection.calculate_profit(
        stars, float(total_price), float(rate), float(payment_fee),
    )))
    amount_without_commission = total_price - actual_profit

    assert actual_profit == expected_profit == Decimal('60.00')
    assert amount_without_commission == Decimal('190.00')
    assert amount_without_commission + actual_profit == total_price


@pytest.mark.asyncio
async def test_xtr_gross_up_compounds_all_configured_fees_and_rounds_up(monkeypatch):
    fees = {
        'telegram_star_to_usd_equivalent': 0.01,
        'ton_to_usdt_spot_fee_percent': 0.02,
        'ton_network_fee_percent': 0.03,
        'p2p_premium_percent_from_db': 0.01,
    }
    monkeypatch.setattr(telegram_stars.admin, 'get_recharge_xtr_commissions', AsyncMock(return_value=fees))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value=100.0))

    price_rub = Decimal('980.00')
    base_rate = Decimal(100)
    p2p_premium = Decimal('0.01')
    spot_fee = Decimal('0.02')
    network_fee = Decimal('0.03')
    usd_per_star = Decimal('0.01')
    needed_stars = (
        price_rub / (base_rate * (1 + p2p_premium))
        / (1 - spot_fee) / (1 - network_fee) / usd_per_star
    )

    actual = await telegram_stars.convert_to_stars(float(price_rub))

    assert actual == int(needed_stars.to_integral_value(rounding=ROUND_CEILING))
    assert actual == 1021


@pytest.mark.asyncio
@pytest.mark.parametrize('fees', [
    {},
    {'telegram_star_to_usd_equivalent': 0, 'ton_to_usdt_spot_fee_percent': 0,
     'ton_network_fee_percent': 0, 'p2p_premium_percent_from_db': 0},
    {'telegram_star_to_usd_equivalent': 'NaN', 'ton_to_usdt_spot_fee_percent': 0,
     'ton_network_fee_percent': 0, 'p2p_premium_percent_from_db': 0},
    {'telegram_star_to_usd_equivalent': 0.01, 'ton_to_usdt_spot_fee_percent': 'NaN',
     'ton_network_fee_percent': 0, 'p2p_premium_percent_from_db': 0},
    {'telegram_star_to_usd_equivalent': 0.01, 'ton_to_usdt_spot_fee_percent': 0,
     'ton_network_fee_percent': 1, 'p2p_premium_percent_from_db': 0},
    {'telegram_star_to_usd_equivalent': 0.01, 'ton_to_usdt_spot_fee_percent': 0,
     'ton_network_fee_percent': 0, 'p2p_premium_percent_from_db': 'NaN'},
])
async def test_xtr_invalid_or_missing_settings_return_no_invoice_not_zero_stars(monkeypatch, fees):
    monkeypatch.setattr(telegram_stars.admin, 'get_recharge_xtr_commissions', AsyncMock(return_value=fees))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value=100.0))

    assert await telegram_stars.convert_to_stars(100) is None


@pytest.mark.asyncio
async def test_xtr_zero_fees_with_valid_base_charge_positive_stars(monkeypatch):
    fees = {
        'telegram_star_to_usd_equivalent': 1,
        'ton_to_usdt_spot_fee_percent': 0,
        'ton_network_fee_percent': 0,
        'p2p_premium_percent_from_db': 0,
    }
    monkeypatch.setattr(telegram_stars.admin, 'get_recharge_xtr_commissions', AsyncMock(return_value=fees))
    monkeypatch.setattr(usdt, 'to_rub_rate', AsyncMock(return_value=100.0))

    result = await telegram_stars.convert_to_stars(Decimal('0.01'))

    assert result == 1
    assert result > 0


@pytest.mark.asyncio
async def test_stars_order_rejects_unconfigured_price_ranges(monkeypatch):
    monkeypatch.setattr(
        tg_stars_order.admin, 'get_tg_stars_price_ranges_in_rub', AsyncMock(return_value=[]),
    )

    with pytest.raises(ValueError, match='not configured'):
        await tg_stars_order.calculate_price_rub(99)


@pytest.mark.asyncio
async def test_referral_percent_is_applied_to_credited_rub_and_not_usd_invoice(monkeypatch):
    quote = usd.build_recharge_quote('10', 'USD', '98', 5)
    payment = {
        'user_id': 42,
        'amount_rub': quote['credited_amount_rub'],
        'currency': 'RUB',
        'status': None,
    }
    monkeypatch.setattr(balance_recharge.admin, 'get_payment_info', AsyncMock(return_value=payment))
    monkeypatch.setattr(balance_recharge.users, 'get_inviter_id', AsyncMock(return_value=7))
    monkeypatch.setattr(balance_recharge.users, 'is_registered', AsyncMock(return_value=True))
    monkeypatch.setattr(balance_recharge.admin, 'get_referral_deposit_reward', AsyncMock(return_value='12.5'))
    captured_settlements = []

    async def prepare_settlement(_payment_id, settlement):
        captured_settlements.append(settlement)
        return settlement

    monkeypatch.setattr(balance_recharge.admin, 'prepare_payment_settlement', prepare_settlement)
    credit = AsyncMock(side_effect=[{'balance_after': 931.0}, {'balance_after': 116.0}])
    monkeypatch.setattr(balance_recharge.users, 'credit_once', credit)
    monkeypatch.setattr(balance_recharge.transactions, 'save_credit_once', AsyncMock(return_value=True))
    monkeypatch.setattr(balance_recharge.usd, 'notification_amount', AsyncMock(return_value=(1.16, 'USD')))
    monkeypatch.setattr(balance_recharge.users, 'get_user_lang', AsyncMock(return_value='en'))
    monkeypatch.setattr(balance_recharge.bot, 'send_message', AsyncMock())

    await balance_recharge.apply_payment_credit(42, quote['credited_amount_rub'], 'SW42_N010')

    settlement = captured_settlements[0]
    expected_reward = oracle_money(Decimal(str(quote['credited_amount_rub'])) * Decimal('12.5') / 100, ROUND_FLOOR)
    assert Decimal(str(settlement['referral_amount_rub'])) == expected_reward == Decimal('116.37')
    assert credit.await_args_list[0].args[1] == 931.0
    assert credit.await_args_list[1].args[1] == 116.37
