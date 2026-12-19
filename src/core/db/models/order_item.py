from pydantic import BaseModel
from typing import Optional
from pydantic.dataclasses import dataclass
from enums.orders.order_status import OrderStatus
from enums.orders.service_type import ServiceType


class OrderItem(BaseModel):
    creation_date: Optional[str]
    updated_at: Optional[str]
    internal_order_id: str
    backend_order_id: Optional[str | int]
    user_id: int
    service_type: ServiceType
    service_id: Optional[int]
    service_name: Optional[str]
    provider_service_type: Optional[str] = None
    provider_http_status: Optional[int] = None
    provider_error_message: Optional[str] = None
    subscription_posts: Optional[int] = None
    subscription_min: Optional[int] = None
    subscription_max: Optional[int] = None
    url: str
    quantity: int
    amount_without_commission: float
    total_amount: float
    profit: float
    canceling_is_available: Optional[bool]
    order_status: OrderStatus = OrderStatus.UNPAID
    deleted: bool = False
    is_money_returned: bool = False
    payment_started: bool = False
    payment_attempt: str | None = None
    execution_queue_state: str | None = None
    provider_submission_state: str | None = None
    refund_amount_rub: float | None = None
    refund_state: str | None = None

    def __init__(
        self,
        internal_order_id: str,
        user_id: int,
        service_type: ServiceType,
        url: str,
        quantity: int,
        amount_without_commission: float,
        total_amount: float,
        profit: float,
        creation_date: Optional[str] = None,
        updated_at: Optional[str] = None,
        backend_order_id: Optional[str | int] = None,
        service_id: Optional[int] = None,
        service_name: Optional[str] = None,
        provider_service_type: Optional[str] = None,
        provider_http_status: Optional[int] = None,
        provider_error_message: Optional[str] = None,
        subscription_posts: Optional[int] = None,
        subscription_min: Optional[int] = None,
        subscription_max: Optional[int] = None,
        canceling_is_available: Optional[bool] = None,
        order_status: OrderStatus = OrderStatus.UNPAID,
        deleted: bool = False,
        is_money_returned: bool = False,
        payment_started: bool = False,
        payment_attempt: str | None = None,
        execution_queue_state: str | None = None,
        provider_submission_state: str | None = None,
        refund_amount_rub: float | None = None,
        refund_state: str | None = None,
    ):
        # передаём все аргументы в pydantic.BaseModel
        super().__init__(
            creation_date=creation_date,
            updated_at=updated_at,
            internal_order_id=internal_order_id,
            backend_order_id=backend_order_id,
            user_id=user_id,
            service_type=service_type,
            service_id=service_id,
            service_name=service_name,
            provider_service_type=provider_service_type,
            provider_http_status=provider_http_status,
            provider_error_message=provider_error_message,
            subscription_posts=subscription_posts,
            subscription_min=subscription_min,
            subscription_max=subscription_max,
            url=url,
            quantity=quantity,
            amount_without_commission=amount_without_commission,
            total_amount=total_amount,
            profit=profit,
            canceling_is_available=canceling_is_available,
            order_status=order_status,
            deleted=deleted,
            is_money_returned=is_money_returned,
            payment_started=payment_started,
            payment_attempt=payment_attempt,
            execution_queue_state=execution_queue_state,
            provider_submission_state=provider_submission_state,
            refund_amount_rub=refund_amount_rub,
            refund_state=refund_state,
        )

