from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

from core.db import admin, users
from utils.currencies import usdt

CENT = Decimal('0.01')


class RateUnavailable(ValueError):
    pass


def decimal_amount(value):
    try:
        amount = Decimal(str(value).strip().replace(',', '.'))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('Invalid amount') from None
    if not amount.is_finite() or abs(amount) > Decimal(1000000000000):
        raise ValueError('Invalid amount')
    return amount


def money(value):
    return decimal_amount(value).quantize(CENT, rounding=ROUND_HALF_UP)


def money_floor(value):
    return decimal_amount(value).quantize(CENT, rounding=ROUND_FLOOR)


async def to_rub_rate():
    settings = await admin.get_exchange_rates() or {}
    override = settings.get('usd_to_rub_rate_override')
    if override is not None:
        rate = usdt.positive_rate(override)
    else:
        try:
            margin = decimal_amount(settings.get('usd_rate_margin_rub', 2))
        except ValueError:
            raise RateUnavailable('Invalid margin') from None
        base = usdt.positive_rate(await usdt.to_rub_rate())
        rate = usdt.positive_rate(base - margin) if base is not None and margin >= 0 else None
    if rate is None:
        raise RateUnavailable('USD rate is unavailable')
    return rate


def from_rub(amount, rate: Decimal | float | str = 1) -> Decimal:
    valid_rate = usdt.positive_rate(rate)
    if valid_rate is None:
        raise RateUnavailable('USD rate is unavailable')
    return money(decimal_amount(amount) / valid_rate)


def minimum_from_rub(amount, rate) -> Decimal:
    return (decimal_amount(amount) / decimal_amount(rate)).quantize(CENT, rounding=ROUND_CEILING)


def tariff_from_rub(amount, rate):
    return f'{price_from_rub(amount, rate):.2f}'


def price_from_rub(amount, rate) -> Decimal:
    """A displayed selling price must cover the canonical RUB price, not underfund it."""
    valid_rate = usdt.positive_rate(rate)
    if valid_rate is None:
        raise RateUnavailable('USD rate is unavailable')
    return (decimal_amount(amount) / valid_rate).quantize(CENT, rounding=ROUND_CEILING)


async def display_context(user_id) -> tuple[str, Decimal]:
    currency = await users.get_user_currency(user_id)
    if currency == 'USD':
        try:
            return currency, await to_rub_rate()
        except RateUnavailable:
            # An unavailable equivalent is explicitly labelled RUB, never USD.
            pass
    return 'RUB', Decimal(1)


def build_recharge_quote(amount, currency, rate, commission,
                         minimum_rub: Decimal | float | str = 0):
    original = money(amount)
    rate = Decimal(1) if currency == 'RUB' else decimal_amount(rate)
    commission = decimal_amount(commission)
    if currency not in ('RUB', 'USD') or rate <= 0 or original <= 0 or not 0 <= commission < 100:
        raise ValueError('Invalid recharge quote')
    invoice = original if currency == 'RUB' else money(original * rate)
    if invoice <= 0 or invoice < decimal_amount(minimum_rub):
        raise ValueError('Amount below minimum')
    credited = money_floor(invoice * (1 - commission / 100))
    if credited <= 0:
        raise ValueError('Amount below minimum')
    return {
        'input_currency': currency,
        'input_amount': float(original),
        'conversion_rate': str(rate),
        'invoice_amount_rub': float(invoice),
        'credited_amount_rub': float(credited),
        'credited_amount_display': float(credited if currency == 'RUB' else from_rub(credited, rate)),
    }


async def notification_amount(user_id, amount):
    currency, rate = await display_context(user_id)
    return float(from_rub(amount, rate)), currency


def quote_fields(data):
    fields = ('input_currency', 'input_amount', 'conversion_rate', 'invoice_amount_rub',
              'credited_amount_rub', 'credited_amount_display')
    return {key: data[key] for key in fields if key in data}
