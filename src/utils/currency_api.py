import aiohttp

from config import COINGECKO_API_KEY


async def get_actual_usdt_price():
    """Return CoinGecko USDT/RUB without blocking the event loop."""
    params = {'ids': 'tether', 'vs_currencies': 'rub', 'x_cg_demo_api_key': COINGECKO_API_KEY}
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session,
            session.get('https://api.coingecko.com/api/v3/simple/price', params=params) as response,
        ):
            response.raise_for_status()
            data = await response.json()
            tether = data.get('tether') if isinstance(data, dict) else None
            return tether.get('rub') if isinstance(tether, dict) else None
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
        return None
