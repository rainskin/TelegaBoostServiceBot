from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State


class NewOrder(StatesGroup):
    choosing_quantity = State()
    choosing_subscription_posts = State()
    choosing_subscription_min = State()
    choosing_subscription_max = State()
    waiting_for_url = State()
    check_details = State()


class BuyStars(StatesGroup):
    waiting_for_amount = State()
    waiting_for_username = State()
    confirmation = State()


class BalanceRecharge(StatesGroup):
    choosing_amount = State()


class ManageOrders(StatesGroup):
    cancel_order = State()
    scroll_orders = State()


class Payment(StatesGroup):
    choosing_method = State()


class AdminStates(StatesGroup):
    to_take_orders_into_work = State()
    waiting_for_balance_user_id = State()
    waiting_for_balance_currency = State()
    waiting_for_balance_amount = State()
    waiting_for_balance_confirmation = State()


class Newsletter(StatesGroup):
    wait_for_message = State()
    confirm_message = State()

