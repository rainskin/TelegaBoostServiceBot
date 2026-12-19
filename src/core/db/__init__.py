from .users import users
from .orders import orders
from .admin import admin
from .promo import promo
from .transactions import transactions
from .main_orders_queue import orders_queue

async def init():
    await users.init()
    await orders.init()
    await orders_queue.init()
    await promo.init()
    await transactions.init()
    await admin.init()
