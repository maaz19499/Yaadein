from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import get_current_user, get_db
from src.config import settings
from src.core.invitations import compute_expires_at, event_date_error
from src.core.plans import get_addons, get_plan
from src.models.event import Event
from src.models.invitation import Invitation
from src.models.payment import Payment
from src.models.user import User
from src.schemas.payment import (
    PaymentOrderRequest,
    PaymentOrderResponse,
    PaymentResponse,
    PaymentVerifyRequest,
)
from src.services import razorpay

logger = logging.getLogger(__name__)

router = APIRouter(tags=["payments"])


def _to_response(
    payment: Payment,
    event_status: str | None,
    invitation_status: str | None = None,
) -> PaymentResponse:
    return PaymentResponse(
        id=payment.id,
        user_id=payment.user_id,
        event_id=payment.event_id,
        invitation_id=payment.invitation_id,
        plan=payment.plan,
        amount=payment.amount,
        status=payment.status,
        order_id=payment.order_id,
        razorpay_payment_id=payment.razorpay_payment_id,
        add_on_ids=payment.add_on_ids,
        created_at=payment.created_at,
        event_status=event_status,
        invitation_status=invitation_status,
    )


def _ensure_host_or_admin(event: Event, user: User, action: str) -> None:
    if event.host_id != user.id and user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have permission to {action} for this event.",
        )


def publish_invitation(invitation: Invitation, now: datetime) -> bool:
    """Publish a paid invitation. Returns False if it cannot be published.

    The money is already taken when this runs, so a failure here must not undo the
    payment. The invitation stays as it was and the problem is logged for a human.
    """
    if invitation.status == "published":
        return True
    if invitation.status == "unpublished":
        logger.error("Paid invitation %s was taken down; not publishing", invitation.id)
        return False
    if not invitation.slug:
        # The hold lapsed and someone else took the name while the buyer was paying.
        logger.error("Paid invitation %s has lost its name", invitation.id)
        return False
    if invitation.event_date is None:
        logger.error("Paid invitation %s has no event date", invitation.id)
        return False
    date_problem = event_date_error(invitation.event_date, now)
    if date_problem:
        logger.error(
            "Paid invitation %s cannot be published: %s", invitation.id, date_problem
        )
        return False

    invitation.status = "published"
    invitation.published_at = now
    invitation.expires_at = compute_expires_at(invitation.event_date)
    return True


async def _activate_payment(
    db: AsyncSession, payment: Payment, razorpay_payment_id: str
) -> tuple[Event | None, Invitation | None]:
    """Mark a payment successful and activate what it paid for. Idempotent.

    A payment is for an event (``event_id``) or an invitation (``invitation_id``).
    The caller must hold a row lock on `payment` (SELECT ... FOR UPDATE) so that
    the checkout verify call and the webhook cannot both apply the add-ons.
    """
    event: Event | None = None
    if payment.event_id:
        event = (
            await db.execute(select(Event).where(Event.id == payment.event_id))
        ).scalar_one_or_none()
    invitation: Invitation | None = None
    if payment.invitation_id:
        invitation = (
            await db.execute(
                select(Invitation).where(Invitation.id == payment.invitation_id)
            )
        ).scalar_one_or_none()

    if payment.status == "success":
        return event, invitation

    payment.status = "success"
    payment.razorpay_payment_id = razorpay_payment_id
    now = datetime.now(timezone.utc)

    if invitation:
        if publish_invitation(invitation, now):
            db.add(invitation)

    if event:
        # The paid window starts at payment time, not at event creation.
        plan = get_plan(payment.plan or event.plan)
        extra_days = sum(
            a.extra_upload_days for a in get_addons(payment.add_on_ids or [])
        )
        event.status = "active"
        event.storage_expires_at = now + timedelta(days=plan.storage_days)
        event.upload_expires_at = now + timedelta(days=plan.upload_days + extra_days)
        db.add(event)

    db.add(payment)
    return event, invitation


@router.get("/events/{event_id}", response_model=PaymentResponse)
async def get_event_payment(
    event_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaymentResponse:
    """Fetches the latest payment record associated with an event."""
    event_res = await db.execute(select(Event).where(Event.id == event_id))
    event = event_res.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    _ensure_host_or_admin(event, current_user, "view payments")

    payment_res = await db.execute(
        select(Payment)
        .where(Payment.event_id == event_id)
        .order_by(Payment.created_at.desc())
    )
    payment = payment_res.scalars().first()
    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No payment record found for this event.",
        )

    return _to_response(payment, event.status)


@router.post(
    "/orders", response_model=PaymentOrderResponse, status_code=status.HTTP_201_CREATED
)
async def create_payment_order(
    payload: PaymentOrderRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaymentOrderResponse:
    """Creates a Razorpay order priced by the server from the event's plan."""
    event_res = await db.execute(select(Event).where(Event.id == payload.event_id))
    event = event_res.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )
    _ensure_host_or_admin(event, current_user, "pay")

    if event.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This event does not require payment.",
        )

    try:
        plan = get_plan(payload.plan or event.plan)
        addons = get_addons(payload.add_on_ids)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if plan.price_paise is None or plan.is_free:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Plan '{plan.code}' cannot be purchased online.",
        )

    # The host picks the plan at checkout (the event is created before this step).
    event.plan = plan.code

    amount_paise = plan.price_paise + sum(a.price_paise for a in addons)

    # Reuse the pending payment created with the event if it has no order yet.
    payment_res = await db.execute(
        select(Payment)
        .where(Payment.event_id == event.id, Payment.status == "pending")
        .order_by(Payment.created_at.desc())
    )
    payment = payment_res.scalars().first()
    if payment is None or payment.order_id is not None:
        payment = Payment(
            user_id=current_user.id,
            event_id=event.id,
            plan=plan.code,
            status="pending",
        )
        db.add(payment)
        await db.flush()

    try:
        order = await razorpay.create_order(
            amount_paise=amount_paise,
            receipt=f"pay_{payment.id.hex}",
            notes={"event_id": str(event.id), "payment_id": str(payment.id)},
        )
    except razorpay.RazorpayNotConfiguredError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payments are not configured.",
        )
    except razorpay.RazorpayApiError:
        logger.exception("Razorpay order creation failed for event %s", event.id)
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not create the payment order. Please try again.",
        )

    payment.plan = plan.code
    payment.amount = Decimal(amount_paise) / 100
    payment.order_id = str(order["id"])
    payment.add_on_ids = [a.code for a in addons]
    await db.commit()

    key_id = settings.RAZORPAY_KEY_ID or ""
    return PaymentOrderResponse(
        payment_id=payment.id,
        order_id=payment.order_id,
        amount_paise=amount_paise,
        key_id=key_id,
    )


@router.post("/verify", response_model=PaymentResponse)
async def verify_payment(
    payload: PaymentVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> PaymentResponse:
    """Verifies the Razorpay checkout signature, then activates the event."""
    payment_res = await db.execute(
        select(Payment)
        .where(Payment.order_id == payload.razorpay_order_id)
        .with_for_update()
    )
    payment = payment_res.scalar_one_or_none()
    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment order not found.",
        )

    if payment.user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to verify this payment.",
        )

    if payment.status == "refunded":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment has been refunded.",
        )

    try:
        signature_ok = razorpay.verify_payment_signature(
            payload.razorpay_order_id,
            payload.razorpay_payment_id,
            payload.razorpay_signature,
        )
    except razorpay.RazorpayNotConfiguredError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payments are not configured.",
        )
    if not signature_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment signature.",
        )

    event, invitation = await _activate_payment(
        db, payment, payload.razorpay_payment_id
    )
    await db.commit()
    await db.refresh(payment)
    return _to_response(
        payment,
        event.status if event else None,
        invitation.status if invitation else None,
    )


@router.post("/webhook")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Razorpay server-to-server events. Authenticated by signature only."""
    body = await request.body()
    if not x_razorpay_signature:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing signature.",
        )
    try:
        signature_ok = razorpay.verify_webhook_signature(body, x_razorpay_signature)
    except razorpay.RazorpayNotConfiguredError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payments are not configured.",
        )
    if not signature_ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid signature.",
        )

    try:
        event_payload: dict[str, Any] = json.loads(body)
        entity: dict[str, Any] = event_payload["payload"]["payment"]["entity"]
        event_name = str(event_payload["event"])
        order_id = str(entity["order_id"])
        razorpay_payment_id = str(entity["id"])
    except ValueError, KeyError, TypeError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed webhook payload.",
        )

    if event_name not in ("payment.captured", "payment.failed"):
        return {"status": "ignored"}

    payment_res = await db.execute(
        select(Payment).where(Payment.order_id == order_id).with_for_update()
    )
    payment = payment_res.scalar_one_or_none()
    if not payment:
        # Not one of ours (or a stale order); retrying will not help.
        logger.warning("Webhook for unknown order %s", order_id)
        return {"status": "unknown_order"}

    if event_name == "payment.captured":
        if payment.status != "refunded":
            await _activate_payment(db, payment, razorpay_payment_id)
    elif payment.status == "pending":
        payment.status = "failed"
        payment.razorpay_payment_id = razorpay_payment_id
        db.add(payment)

    await db.commit()
    return {"status": "ok"}
