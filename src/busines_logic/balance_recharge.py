import logging
from datetime import UTC, datetime

from busines_logic.referrals_managment import is_valid_inviter
from core.db import admin, users
from core.db.models.transaction_item import TransactionItem
from core.db.transactions import transactions
from core.localisation.texts import messages
from enums.transaction_type import TransactionType
from loader import bot
from utils.currencies import usd

logger = logging.getLogger(__name__)


async def apply_manual_deposit(
    *,
    admin_id: int,
    target_user: dict,
    amount: float,
    operation_id: str,
    quote: dict | None = None,
) -> tuple[float, bool]:
    """Credit and log a manual deposit once; amount and balance are in RUB."""
    existing_transaction = await transactions.collection.find_one(
        {'meta.manual_deposit_operation_id': operation_id}, {'balance_after': 1, 'user_id': 1, 'amount': 1}
    )
    if existing_transaction:
        if existing_transaction.get('user_id') != target_user['id'] or existing_transaction.get('amount') != amount:
            raise ValueError('Manual deposit operation mismatch')
        return float(existing_transaction['balance_after']), True
    receipt = await users.credit_once(target_user['id'], amount, f'manual:{operation_id}')
    balance_after = receipt['balance_after']

    meta = {
        'source': 'admin_manual_deposit',
        'manual': True,
        'manual_deposit_operation_id': operation_id,
        'admin_id': admin_id,
        'target_user_id': target_user.get('id'),
        'target_username': target_user.get('username'),
        'target_name': target_user.get('name'),
        'credited_at_utc': datetime.now(UTC).isoformat(),
        **(quote or {}),
    }

    transaction_item = TransactionItem(
        user_id=target_user['id'],
        transaction_type=TransactionType.DEPOSIT,
        amount=round(amount, 2),
        balance_after=balance_after,
        meta=meta,
    )

    transaction_data = (
        transaction_item.model_dump() if hasattr(transaction_item, 'model_dump') else transaction_item.dict()
    )

    result = await transactions.collection.update_one(
        {'meta.manual_deposit_operation_id': operation_id},
        {'$setOnInsert': transaction_data},
        upsert=True
    )

    return balance_after, result.upserted_id is None


async def apply_payment_credit(user_id: int, amount: float, payment_id: str):
    """Replay-safe deposit, transaction and referral credit using durable receipts."""
    amount = float(usd.money(amount))
    if amount <= 0:
        raise ValueError('Invalid credit')
    payment = await admin.get_payment_info(payment_id)
    if not payment or payment.get('user_id') != user_id or payment.get('amount_rub') != amount:
        raise ValueError('Payment mismatch')
    if payment.get('status') in ('successful', 'success'):
        return
    settlement = payment.get('settlement')
    if settlement is None:
        inviter_id = await users.get_inviter_id(user_id)
        reward = 0.0
        if await is_valid_inviter(inviter_id, user_id):
            configured_percentage = await admin.get_referral_deposit_reward()
            try:
                percentage = usd.decimal_amount(configured_percentage)
            except ValueError:
                percentage = None
            if percentage is not None and 0 <= percentage <= 100:
                reward = float(usd.money_floor(usd.decimal_amount(amount) * percentage / 100))
            else:
                logger.error('Invalid referral percentage, payment credited without referral reward')
        else:
            inviter_id = None
        settlement = await admin.prepare_payment_settlement(payment_id, {
            'inviter_id': inviter_id,
            'referral_amount_rub': reward,
        })
    if settlement is None:
        # A concurrent delivery may already have moved the completed payment.
        payment = await admin.get_payment_info(payment_id)
        if payment and payment.get('status') in ('successful', 'success'):
            return
        raise ValueError('Payment settlement unavailable')
    operation_id = f'payment:{payment_id}'
    receipt = await users.credit_once(user_id, amount, operation_id)
    await transactions.save_credit_once(TransactionItem(
        user_id=user_id, transaction_type=TransactionType.DEPOSIT,
        amount=amount, balance_after=receipt['balance_after'],
        meta={'payment_id': payment_id, **usd.quote_fields(payment)},
    ), operation_id)
    inviter_id = settlement.get('inviter_id')
    try:
        stored_reward = usd.decimal_amount(settlement.get('referral_amount_rub', 0))
    except ValueError:
        stored_reward = 0
    if (0 < stored_reward <= usd.decimal_amount(amount) and stored_reward == usd.money(stored_reward)
            and await is_valid_inviter(inviter_id, user_id)):
        reward = float(stored_reward)
        referral_operation = f'referral:{payment_id}'
        referral_receipt = await users.credit_once(inviter_id, reward, referral_operation, referral=True)
        inserted = await transactions.save_credit_once(TransactionItem(
            user_id=inviter_id, transaction_type=TransactionType.REFERRAL_REWARD,
            amount=-abs(reward), balance_after=referral_receipt['balance_after'],
            meta={'payment_id': payment_id, 'referral_id': user_id},
        ), referral_operation)
        if inserted:
            try:
                display_amount, currency = await usd.notification_amount(inviter_id, reward)
                lang = await users.get_user_lang(inviter_id) or 'ru'
                await bot.send_message(inviter_id, messages.referral_reward_received[lang].format(
                    amount=display_amount, currency=currency))
            except Exception:
                # Delivery must not affect a completed monetary operation.
                logger.exception('Could not deliver referral reward notification to %s', inviter_id)


def payment_receipt_text(payment, lang):
    if 'input_currency' in payment:
        return messages.balance_recharge_successfully_paid[lang].format(
            amount=f"{payment['credited_amount_display']:.2f}", currency=payment['input_currency']
        ) + '\n\n' + messages.get_recharge_quote_text(lang, payment)
    return messages.balance_recharge_successfully_paid[lang].format(
        amount=f"{payment['amount_rub']:.2f}", currency='RUB'
    )
