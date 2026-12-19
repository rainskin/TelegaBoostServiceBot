import asyncio
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from core.db import admin
from utils.currency_api import get_actual_usdt_price

_rate_lock = asyncio.Lock()


def positive_rate(value):
    try:
        rate = Decimal(str(value))
        return rate if rate.is_finite() and rate > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def rate_age(updated_at):
    if isinstance(updated_at, datetime):
        parsed = updated_at
    else:
        parsed = None
        for date_format in (admin.default_datetime_format, '%d-%m-%Y %H:%M'):
            try:
                parsed = datetime.strptime(updated_at, date_format)
                break
            except (ValueError, TypeError):
                pass
    if parsed is None:
        return float('inf')
    now = datetime.now(UTC) if parsed.tzinfo else datetime.now()
    age = (now - parsed).total_seconds()
    return age if age >= 0 else float('inf')


async def to_rub_rate():
    """Base rate for Stars, without the USD margin or override."""
    async with _rate_lock:
        settings = await admin.get_exchange_rates() or {}
        cached = positive_rate(settings.get('usdt_to_rub_rate'))
        age = rate_age(settings.get('updated_at'))
        interval = positive_rate(settings.get('update_interval_in_seconds')) or Decimal(3600)
        if cached and age < min(float(interval), 86400):
            return float(cached)
        fresh = positive_rate(await get_actual_usdt_price())
        if fresh:
            await admin.update_exchange_rates(float(fresh))
            return float(fresh)
        return float(cached) if cached and age <= 86400 else None
