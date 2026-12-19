from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

import config
from core.db.users import users
from core.storage import storage
from loader import bot
from utils.keyboards import navigation_kb, categories, admin
from core.localisation.texts import messages
from utils.currencies import usd


async def return_to_menu(user_id: int, state: FSMContext):
    await state.set_state(None)
    lang = await users.get_user_lang(user_id) or 'ru'
    user_balance = await users.get_balance(user_id)
    currency, rate = await usd.display_context(user_id)

    key = StorageKey(bot_id=bot.id, chat_id=user_id, user_id=user_id)
    await storage.delete_data(key)

    if not user_balance:
        msg_text = messages.main_menu[lang]
    else:
        user_balance_text = messages.your_balance[lang].format(amount=usd.from_rub(user_balance, rate), currency=currency)
        msg_text = (f'{messages.main_menu[lang]} \n\n'
                    f'{user_balance_text}')

    selected_currency = await users.get_user_currency(user_id)
    if selected_currency == 'USD':
        msg_text += '\n\n' + (messages.usd_balance_note[lang] if currency == 'USD'
                              else messages.currency_rate_unavailable[lang])
    await bot.send_message(user_id, msg_text, reply_markup=navigation_kb.main_menu(lang, selected_currency).as_markup())


async def get_categories(user_id: int):
    lang = await users.get_user_lang(user_id) or 'ru'
    kb = await categories.get_categories(user_id, lang)
    await bot.send_message(user_id, messages.plans[lang], reply_markup=kb.as_markup())


async def get_admin_menu(user_id: int):
    if user_id != config.ADMIN_ID:
        return

    text = f'<b>🧑🏻‍💻 Админ панель:</b>'
    await bot.send_message(user_id, text, reply_markup=admin.admin_menu().as_markup())
