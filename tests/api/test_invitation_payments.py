"""Paying for an invitation (B5): the order, verify, webhook and the failure cases.

Mirrors tests/api/test_payments.py (same Razorpay mock and signature helpers).
"""

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.core.invitations import SLUG_RESERVATION_MINUTES, compute_expires_at
from src.core.plans import INVITATION_PRICE_PAISE
from src.models.invitation import Invitation
from src.models.payment import Payment
from tests.api.test_events import create_test_user, delete_test_user
from tests.api.test_payments import (
    KEY_SECRET,
    WEBHOOK_SECRET,
    _checkout_signature,
    _webhook,
)
from tests.schemas.test_invitation_schemas import base_content

BASE = "/api/v1/invitations"
PAY = "/api/v1/payments"


def _slug() -> str:
    return f"pay-{uuid.uuid4().hex[:10]}"


def _future(days: int) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


@pytest.fixture(autouse=True)
def razorpay_config(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", KEY_SECRET)
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)

    async def fake_create_order(
        amount_paise: int, receipt: str, notes: dict[str, str]
    ) -> dict[str, Any]:
        return {"id": f"order_{uuid.uuid4().hex[:14]}", "amount": amount_paise}

    mock = AsyncMock(side_effect=fake_create_order)
    monkeypatch.setattr("src.services.razorpay.create_order", mock)
    return mock


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_hit(key: str, window_seconds: int) -> int | None:
        return 1

    monkeypatch.setattr("src.services.rate_limit.hit", fake_hit)


class Shop:
    def __init__(
        self,
        client: TestClient,
        db: AsyncSession,
        owner_id: uuid.UUID,
        owner: dict[str, str],
        other: dict[str, str],
    ) -> None:
        self.client = client
        self.db = db
        self.owner_id = owner_id
        self.owner = owner
        self.other = other

    def ready_invitation(self, *, slug: str | None = None, days: int = 30) -> str:
        """A draft that is complete enough to pay for: content, date and name."""
        res = self.client.post(
            BASE,
            json={"templateId": "wedding-hindu-phere", "content": base_content()},
            headers=self.owner,
        )
        assert res.status_code == 201, res.text
        inv = res.json()["id"]
        patched = self.client.patch(
            f"{BASE}/{inv}", json={"eventDate": _future(days)}, headers=self.owner
        )
        assert patched.status_code == 200, patched.text
        claimed = self.client.put(
            f"{BASE}/{inv}/slug", json={"slug": slug or _slug()}, headers=self.owner
        )
        assert claimed.status_code == 200, claimed.text
        return inv

    def order(self, inv: str, headers: dict[str, str] | None = None) -> Any:
        return self.client.post(f"{BASE}/{inv}/order", headers=headers or self.owner)

    def verify(self, order_id: str, payment_id: str = "pay_test_1") -> Any:
        return self.client.post(
            f"{PAY}/verify",
            json={
                "razorpayOrderId": order_id,
                "razorpayPaymentId": payment_id,
                "razorpaySignature": _checkout_signature(order_id, payment_id),
            },
            headers=self.owner,
        )

    async def row(self, inv: str) -> Invitation:
        result = await self.db.execute(
            select(Invitation)
            .where(Invitation.id == uuid.UUID(inv))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()

    async def payments(self, inv: str) -> list[Payment]:
        result = await self.db.execute(
            select(Payment)
            .where(Payment.invitation_id == uuid.UUID(inv))
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())


@pytest.fixture
async def shop(
    client: TestClient, db_session: AsyncSession
) -> AsyncGenerator[Shop, None]:
    owner_id, owner = await create_test_user(db_session, "Payer", "host")
    other_id, other = await create_test_user(db_session, "Bystander", "host")
    yield Shop(client, db_session, owner_id, owner, other)
    await db_session.rollback()
    await db_session.execute(
        delete(Payment).where(Payment.user_id.in_([owner_id, other_id]))
    )
    await db_session.execute(
        delete(Invitation).where(Invitation.owner_id.in_([owner_id, other_id]))
    )
    await db_session.commit()
    await delete_test_user(db_session, owner_id)
    await delete_test_user(db_session, other_id)


# --- the order ----------------------------------------------------------------


async def test_order_is_priced_by_the_server(
    shop: Shop, razorpay_config: AsyncMock
) -> None:
    inv = shop.ready_invitation()
    res = shop.order(inv)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["amountPaise"] == INVITATION_PRICE_PAISE == 149900
    assert body["keyId"] == "rzp_test_key"
    assert razorpay_config.await_args.kwargs["amount_paise"] == 149900

    (payment,) = await shop.payments(inv)
    assert payment.status == "pending"
    assert payment.plan == "invitation"
    assert payment.order_id == body["orderId"]
    assert payment.event_id is None
    assert float(payment.amount or 0) == 1499

    row = await shop.row(inv)
    assert row.status == "pending_payment"
    assert row.published_at is None


async def test_order_ignores_any_client_amount(shop: Shop) -> None:
    inv = shop.ready_invitation()
    res = shop.client.post(
        f"{BASE}/{inv}/order", json={"amountPaise": 100}, headers=shop.owner
    )
    assert res.status_code == 201
    assert res.json()["amountPaise"] == 149900


async def test_order_is_owner_only(shop: Shop) -> None:
    inv = shop.ready_invitation()
    assert shop.order(inv, headers=shop.other).status_code == 404
    assert await shop.payments(inv) == []


async def test_order_needs_a_name_a_date_and_valid_content(shop: Shop) -> None:
    bare = shop.client.post(
        BASE, json={"templateId": "wedding-hindu-phere"}, headers=shop.owner
    ).json()["id"]
    assert "name" in shop.order(bare).json()["detail"]

    shop.client.put(f"{BASE}/{bare}/slug", json={"slug": _slug()}, headers=shop.owner)
    assert "date" in shop.order(bare).json()["detail"]

    shop.client.patch(
        f"{BASE}/{bare}", json={"eventDate": _future(30)}, headers=shop.owner
    )
    res = shop.order(bare)
    assert res.status_code == 422
    assert "details" in res.json()["detail"]
    assert await shop.payments(bare) == []


async def test_order_rejects_a_date_that_is_now_in_the_past(shop: Shop) -> None:
    inv = shop.ready_invitation()
    row = await shop.row(inv)
    row.event_date = datetime.now(timezone.utc).date() - timedelta(days=2)
    await shop.db.commit()
    res = shop.order(inv)
    assert res.status_code == 422
    assert "past" in res.json()["detail"]


async def test_order_twice_returns_the_same_order(
    shop: Shop, razorpay_config: AsyncMock
) -> None:
    inv = shop.ready_invitation()
    first = shop.order(inv).json()
    second = shop.order(inv).json()
    assert first["orderId"] == second["orderId"]
    assert first["paymentId"] == second["paymentId"]
    assert razorpay_config.await_count == 1
    assert len(await shop.payments(inv)) == 1


async def test_order_holds_the_name_for_the_payment_window(shop: Shop) -> None:
    inv = shop.ready_invitation()
    shop.order(inv)
    row = await shop.row(inv)
    # Held well beyond the ordinary 30-minute draft hold.
    assert row.slug_reserved_at is not None
    assert row.slug_reserved_at > datetime.now(timezone.utc) + timedelta(
        minutes=120 - SLUG_RESERVATION_MINUTES
    )


async def test_order_fails_cleanly_when_payments_are_not_configured(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services import razorpay

    async def not_configured(**_: Any) -> dict[str, Any]:
        raise razorpay.RazorpayNotConfiguredError("off")

    monkeypatch.setattr("src.services.razorpay.create_order", not_configured)
    inv = shop.ready_invitation()
    assert shop.order(inv).status_code == 503
    assert await shop.payments(inv) == []
    assert (await shop.row(inv)).status == "draft"


# --- verify -------------------------------------------------------------------


async def test_verify_publishes_the_invitation(shop: Shop) -> None:
    slug = _slug()
    inv = shop.ready_invitation(slug=slug, days=45)
    order_id = shop.order(inv).json()["orderId"]

    res = shop.verify(order_id)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "success"
    assert body["invitationId"] == inv
    assert body["invitationStatus"] == "published"
    assert body["eventStatus"] is None

    row = await shop.row(inv)
    assert row.status == "published"
    assert row.published_at is not None
    assert row.expires_at == compute_expires_at(row.event_date)  # type: ignore[arg-type]

    public = shop.client.get(f"{BASE}/public/{slug}")
    assert public.status_code == 200


async def test_verify_with_a_bad_signature_does_not_publish(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    res = shop.client.post(
        f"{PAY}/verify",
        json={
            "razorpayOrderId": order_id,
            "razorpayPaymentId": "pay_x",
            "razorpaySignature": "nope",
        },
        headers=shop.owner,
    )
    assert res.status_code == 400
    assert (await shop.row(inv)).status == "pending_payment"


async def test_verify_twice_publishes_once(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    shop.verify(order_id)
    first = await shop.row(inv)
    published_at, expires_at = first.published_at, first.expires_at

    again = shop.verify(order_id)
    assert again.status_code == 200
    assert again.json()["invitationStatus"] == "published"
    second = await shop.row(inv)
    assert second.published_at == published_at
    assert second.expires_at == expires_at
    assert len(await shop.payments(inv)) == 1


async def test_someone_else_cannot_verify_my_payment(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    res = shop.client.post(
        f"{PAY}/verify",
        json={
            "razorpayOrderId": order_id,
            "razorpayPaymentId": "pay_x",
            "razorpaySignature": _checkout_signature(order_id, "pay_x"),
        },
        headers=shop.other,
    )
    assert res.status_code == 403
    assert (await shop.row(inv)).status == "pending_payment"


async def test_cannot_order_again_once_published(shop: Shop) -> None:
    inv = shop.ready_invitation()
    shop.verify(shop.order(inv).json()["orderId"])
    assert shop.order(inv).status_code == 409


# --- webhook ------------------------------------------------------------------


async def test_webhook_publishes_the_invitation(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    body, headers = _webhook("payment.captured", order_id, "pay_hook_1")
    res = shop.client.post(f"{PAY}/webhook", content=body, headers=headers)
    assert res.status_code == 200
    row = await shop.row(inv)
    assert row.status == "published"
    assert row.expires_at is not None


async def test_webhook_after_verify_changes_nothing(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    shop.verify(order_id)
    before = await shop.row(inv)
    published_at = before.published_at

    body, headers = _webhook("payment.captured", order_id, "pay_hook_2")
    assert (
        shop.client.post(f"{PAY}/webhook", content=body, headers=headers).status_code
        == 200
    )
    after = await shop.row(inv)
    assert after.published_at == published_at
    assert after.status == "published"


async def test_failed_payment_leaves_the_invitation_unpublished(shop: Shop) -> None:
    inv = shop.ready_invitation()
    order_id = shop.order(inv).json()["orderId"]
    body, headers = _webhook("payment.failed", order_id, "pay_hook_3")
    assert (
        shop.client.post(f"{PAY}/webhook", content=body, headers=headers).status_code
        == 200
    )
    (payment,) = await shop.payments(inv)
    assert payment.status == "failed"
    assert (await shop.row(inv)).status == "pending_payment"

    # The owner can try again with a fresh order.
    retry = shop.order(inv)
    assert retry.status_code == 201
    assert retry.json()["orderId"] != order_id


# --- the name is lost while paying --------------------------------------------


async def _lose_the_name(shop: Shop, inv: str, slug: str) -> None:
    """Lapse the hold, then let another user take the name (as set_slug allows)."""
    row = await shop.row(inv)
    row.slug_reserved_at = datetime.now(timezone.utc) - timedelta(days=1)
    await shop.db.commit()

    other_inv = shop.client.post(
        BASE, json={"templateId": "wedding-hindu-phere"}, headers=shop.other
    ).json()["id"]
    taken = shop.client.put(
        f"{BASE}/{other_inv}/slug", json={"slug": slug}, headers=shop.other
    )
    assert taken.status_code == 200, taken.text
    assert (await shop.row(inv)).slug is None


async def test_payment_after_losing_the_name_is_kept_and_not_published(
    shop: Shop,
) -> None:
    slug = _slug()
    inv = shop.ready_invitation(slug=slug)
    order_id = shop.order(inv).json()["orderId"]
    await _lose_the_name(shop, inv, slug)

    res = shop.verify(order_id)
    # The money was taken, so the payment is recorded as successful ...
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "success"
    # ... but the page is not published without a name.
    assert res.json()["invitationStatus"] != "published"
    row = await shop.row(inv)
    assert row.status != "published"
    assert row.published_at is None


async def test_owner_who_paid_but_lost_the_name_is_never_charged_again(
    shop: Shop,
) -> None:
    slug = _slug()
    inv = shop.ready_invitation(slug=slug)
    order_id = shop.order(inv).json()["orderId"]
    await _lose_the_name(shop, inv, slug)
    shop.verify(order_id)

    # Without a name the order endpoint still refuses, and no new payment appears.
    assert shop.order(inv).status_code == 422

    fresh = _slug()
    claimed = shop.client.put(
        f"{BASE}/{inv}/slug", json={"slug": fresh}, headers=shop.owner
    )
    assert claimed.status_code == 200, claimed.text

    res = shop.order(inv)
    assert res.status_code == 409
    assert "already paid" in res.json()["detail"]
    row = await shop.row(inv)
    assert row.status == "published"
    assert row.slug == fresh
    assert len(await shop.payments(inv)) == 1
