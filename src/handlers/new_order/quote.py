from busines_logic.process_orders.standard_order import (
    calculate_subscription_quantity, get_amount_by_rate_and_quantity, get_subscription_amount_by_rate,
)
from enums.orders.service_type import ServiceType
from utils import api
from utils.currencies import usd


def get_draft(data, provider_service_type=None):
    draft = data.get('order_draft')
    if (not isinstance(draft, dict) or not draft.get('draft_id')
            or draft.get('service_type') != ServiceType.STANDARD.value
            or not api.is_supported_provider_service_type(draft.get('provider_service_type'))
            or (provider_service_type is not None and draft['provider_service_type'] != provider_service_type)):
        return None
    return draft


def get_subscription_selection(data, draft):
    selection = data.get('subscription_selection')
    if not isinstance(selection, dict) or selection.get('draft_id') != draft['draft_id']:
        return None
    return selection


def build_price_quote(draft, quantity=None, subscription_posts=None, subscription_min=None, subscription_max=None):
    min_value, max_value = draft['min_value'], draft['max_value']
    if draft['provider_service_type'] == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE:
        if (type(subscription_posts) is not int or subscription_posts < draft['subscription_posts_min']
                or type(subscription_min) is not int or type(subscription_max) is not int
                or not min_value <= subscription_min < subscription_max <= max_value):
            raise ValueError('Invalid subscription selection')
        quantity = calculate_subscription_quantity(subscription_posts, subscription_min, subscription_max)
        total_amount = get_subscription_amount_by_rate(draft['rate'], subscription_posts, subscription_max)
        cost = get_subscription_amount_by_rate(draft['old_rate'], subscription_posts, subscription_max)
    elif (type(quantity) is not int or not min_value <= quantity <= max_value
          or any(value is not None for value in (subscription_posts, subscription_min, subscription_max))):
        raise ValueError('Invalid order quantity')
    else:
        total_amount = get_amount_by_rate_and_quantity(draft['rate'], quantity)
        cost = get_amount_by_rate_and_quantity(draft['old_rate'], quantity)

    if total_amount < cost:
        raise ValueError('Order price does not cover cost')
    return {
        **draft,
        'quantity': quantity,
        'subscription_posts': subscription_posts,
        'subscription_min': subscription_min,
        'subscription_max': subscription_max,
        'total_amount': total_amount,
        'amount_without_commission': cost,
        'profit': float(usd.money(usd.decimal_amount(total_amount) - usd.decimal_amount(cost))),
    }


def get_price_quote(data):
    draft = get_draft(data)
    quote = data.get('price_quote')
    if not draft or not isinstance(quote, dict) or type(quote.get('quantity_message_id')) is not int:
        return None
    if draft['provider_service_type'] == api.SUBSCRIPTIONS_PROVIDER_SERVICE_TYPE:
        selection = get_subscription_selection(data, draft)
        if (not selection or selection.get('subscription_posts') != quote.get('subscription_posts')
                or selection.get('subscription_min') != quote.get('subscription_min')):
            return None
    try:
        expected = build_price_quote(draft, quote['quantity'], quote['subscription_posts'],
                                     quote['subscription_min'], quote['subscription_max'])
    except (KeyError, ValueError, TypeError):
        return None
    if quote != dict(expected, quantity_message_id=quote['quantity_message_id']):
        return None
    return quote


def get_confirmed_quote(data, message_id):
    quote = get_price_quote(data)
    confirmation = data.get('order_confirmation')
    if (not quote or not isinstance(confirmation, dict) or confirmation.get('price_quote') != quote
            or confirmation.get('confirmation_message_id') != message_id
            or not isinstance(confirmation.get('url'), str) or not confirmation['url']):
        return None
    return dict(quote, url=confirmation['url'])
