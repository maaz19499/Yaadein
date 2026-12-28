from datetime import datetime
from decimal import Decimal
import uuid
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class BaseSchema(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class PaymentOrderRequest(BaseSchema):
    event_id: uuid.UUID
    # Plan to buy. Only honoured while the event is still pending; defaults to the
    # plan the event was created with.
    plan: str | None = None
    add_on_ids: list[str] = Field(default_factory=list)


class PaymentOrderResponse(BaseSchema):
    payment_id: uuid.UUID
    order_id: str
    amount_paise: int
    currency: str = "INR"
    key_id: str


class PaymentVerifyRequest(BaseSchema):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class PaymentResponse(BaseSchema):
    id: uuid.UUID
    user_id: uuid.UUID | None = None
    event_id: uuid.UUID | None = None
    invitation_id: uuid.UUID | None = None
    plan: str | None = None
    # Rupees (the payments.amount column); Razorpay amounts are paise.
    amount: Decimal | float | None = None
    status: str | None = None
    order_id: str | None = None
    razorpay_payment_id: str | None = None
    add_on_ids: list[str] | None = None
    created_at: datetime
    event_status: str | None = None
    invitation_status: str | None = None
