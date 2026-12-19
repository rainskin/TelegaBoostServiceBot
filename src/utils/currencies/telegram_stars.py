from core.db import admin
from utils.currencies import usdt


async def convert_to_stars(service_price_rub):
    """
   Calculates the price of the service in Telegram Stars, taking into account the basic USD/RUB course from the API
    and P2P invoice, as well as all commissions.

    Args:
        service_price_rub (Float): The initial price of the service in rubles (already with margin).

    Returns:
        Int: The number of Telegram Stars, rounded up, or None in case of error.
    """

    from decimal import ROUND_CEILING

    from utils.currencies import usd

    commissions = await admin.get_recharge_xtr_commissions() or {}
    try:
        price = usd.decimal_amount(service_price_rub)
        star_value = usd.decimal_amount(commissions.get('telegram_star_to_usd_equivalent'))
        spot_fee = usd.decimal_amount(commissions.get('ton_to_usdt_spot_fee_percent'))
        network_fee = usd.decimal_amount(commissions.get('ton_network_fee_percent'))
        p2p_premium = usd.decimal_amount(commissions.get('p2p_premium_percent_from_db'))
    except ValueError:
        return None
    if price <= 0 or star_value <= 0 or not 0 <= spot_fee < 1 or not 0 <= network_fee < 1 or p2p_premium < 0:
        return None
    base = usdt.positive_rate(await usdt.to_rub_rate())
    if base is None:
        return None
    required = price / (base * (1 + p2p_premium)) / (1 - spot_fee) / (1 - network_fee) / star_value
    return int(required.to_integral_value(rounding=ROUND_CEILING))
