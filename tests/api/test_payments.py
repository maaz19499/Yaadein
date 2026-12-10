from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.core.plans import get_addons, get_plan
from src.models.event import Event
from src.models.payment import Payment
from tests.api.test_events import create_test_user, delete_test_user

KEY_SECRET = "test_key_secret"
WEBHOOK_SECRET = "test_webhook_secret"


def _hmac(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _checkout_signature(order_id: str, payment_id: str) -> str:
    return _hmac(KEY_SECRET, f"{order_id}|{payment_id}".encode())


def _webhook(event: str, order_id: str, payment_id: str) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(
        {
            "event": event,
            "payload": {"payment": {"entity": {"id": payment_id, "order_id": order_id}}},
        }
    ).encode()
    return body, {
        "X-Razorpay-Signature": _hmac(WEBHOOK_SECRET, body),
        "Content-Type": "application/json",
    }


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


class Scenario:
    def __init__(
        self,
        client: TestClient,
        host_headers: dict[str, str],
        other_headers: dict[str, str],
        event_id: uuid.UUID,
    ) -> None:
        self.client = client
        self.host_headers = host_headers
        self.other_headers = other_headers
        self.event_id = event_id

    def order(
        self, add_on_ids: list[str] | None = None, headers: dict[str, str] | None = None
    ) -> Any:
        return self.client.post(
            "/api/v1/payments/orders",
            json={"eventId": str(self.event_id), "addOnIds": add_on_ids or []},
            headers=headers or self.host_headers,
        )

    def verify(
        self, order_id: str, payment_id: str, signature: str, headers: dict[str, str] | None = None
    ) -> Any:
        return self.client.post(
            "/api/v1/payments/verify",
            json={
                "razorpayOrderId": order_id,
                "razorpayPaymentId": payment_id,
                "razorpaySignature": signature,
            },
            headers=headers or self.host_headers,
        )


@pytest.fixture
async def scenario(
    client: TestClient, db_session: AsyncSession
) -> AsyncGenerator[Scenario, None]:
    host_id, host_headers = await create_test_user(db_session, "Host Vikram", "host")
    other_id, other_headers = await create_test_user(db_session, "Other Host", "host")

    res = client.post(
        "/api/v1/events",
        json={"name": "Vikram Wedding", "plan": "basic", "isWedding": True},
        headers=host_headers,
    )
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["status"] == "pending"
    event_id = uuid.UUID(res.json()["id"])

    try:
        yield Scenario(client, host_headers, other_headers, event_id)
    finally:
        await db_session.rollback()
        await db_session.execute(delete(Payment).where(Payment.event_id == event_id))
        await db_session.execute(delete(Event).where(Event.id == event_id))
        await db_session.commit()
        await delete_test_user(db_session, host_id)
        await delete_test_user(db_session, other_id)


async def _event(db: AsyncSession, event_id: uuid.UUID) -> Event:
    db.expire_all()
    return (await db.execute(select(Event).where(Event.id == event_id))).scalar_one()


async def _payment(db: AsyncSession, order_id: str) -> Payment:
    db.expire_all()
    return (
        await db.execute(select(Payment).where(Payment.order_id == order_id))
    ).scalar_one()


# ---------------------------------------------------------------- plans ----


def test_plan_prices_and_aliases() -> None:
    assert get_plan("basic").price_paise == 59900
    assert get_plan("Pro").code == "premium"
    assert get_plan("starter").is_free
    assert get_plan("elite").price_paise is None
    with pytest.raises(ValueError):
        get_plan("nonsense")


def test_addons_reject_unknown_and_dedupe() -> None:
    assert [a.code for a in get_addons(["qr_2_days", "qr_2_days"])] == ["qr_2_days"]
    with pytest.raises(ValueError):
        get_addons(["free_everything"])


# --------------------------------------------------------------- orders ----


async def test_order_is_priced_by_the_server(
    scenario: Scenario, db_session: AsyncSession, razorpay_config: AsyncMock
) -> None:
    res = scenario.client.post(
        "/api/v1/payments/orders",
        # Client-supplied pricing must be ignored.
        json={"eventId": str(scenario.event_id), "amount": 1, "amountPaise": 1},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    data = res.json()
    assert data["amountPaise"] == 59900
    assert data["keyId"] == "rzp_test_key"
    assert razorpay_config.await_args.kwargs["amount_paise"] == 59900

    payment = await _payment(db_session, data["orderId"])
    assert payment.status == "pending"
    assert float(payment.amount or 0) == 599.0


async def test_order_includes_addons(scenario: Scenario) -> None:
    res = scenario.order(["qr_2_days", "qr_5_days"])
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["amountPaise"] == 59900 + 5000 + 10000


async def test_order_rejects_unknown_addon(scenario: Scenario) -> None:
    assert scenario.order(["made_up"]).status_code == status.HTTP_400_BAD_REQUEST


async def test_order_uses_plan_chosen_at_checkout(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    """The event is created before the plan step, so checkout may pick another plan."""
    res = scenario.client.post(
        "/api/v1/payments/orders",
        json={"eventId": str(scenario.event_id), "plan": "pro", "addOnIds": ["qr_2_days"]},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    assert res.json()["amountPaise"] == 99900 + 5000

    event = await _event(db_session, scenario.event_id)
    assert event.plan == "premium"
    assert event.status == "pending"
    payment = await _payment(db_session, res.json()["orderId"])
    assert payment.plan == "premium"


async def test_order_cannot_pick_a_free_or_unknown_plan(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    for plan in ("starter", "elite", "made_up"):
        res = scenario.client.post(
            "/api/v1/payments/orders",
            json={"eventId": str(scenario.event_id), "plan": plan},
            headers=scenario.host_headers,
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, plan
    assert (await _event(db_session, scenario.event_id)).plan == "basic"


async def test_plan_cannot_change_once_event_is_active(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    scenario.verify(order_id, "pay_1", _checkout_signature(order_id, "pay_1"))
    res = scenario.client.post(
        "/api/v1/payments/orders",
        json={"eventId": str(scenario.event_id), "plan": "pro"},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert (await _event(db_session, scenario.event_id)).plan == "basic"


async def test_order_requires_event_host(scenario: Scenario) -> None:
    res = scenario.order(headers=scenario.other_headers)
    assert res.status_code == status.HTTP_403_FORBIDDEN


async def test_order_requires_auth(scenario: Scenario) -> None:
    res = scenario.client.post(
        "/api/v1/payments/orders", json={"eventId": str(scenario.event_id)}
    )
    assert res.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)


async def test_order_rejected_for_free_event(
    scenario: Scenario, client: TestClient
) -> None:
    free = client.post(
        "/api/v1/events",
        json={"name": "Free", "plan": "starter"},
        headers=scenario.host_headers,
    )
    assert free.json()["status"] == "active"
    res = client.post(
        "/api/v1/payments/orders",
        json={"eventId": free.json()["id"]},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_409_CONFLICT


async def test_order_503_when_not_configured(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services import razorpay

    async def not_configured(**_: Any) -> dict[str, Any]:
        raise razorpay.RazorpayNotConfiguredError("unset")

    monkeypatch.setattr("src.services.razorpay.create_order", not_configured)
    res = scenario.order()
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


# --------------------------------------------------------------- verify ----


async def test_verify_rejects_bad_signature(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    res = scenario.verify(order_id, "pay_123", "0" * 64)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert (await _event(db_session, scenario.event_id)).status == "pending"
    assert (await _payment(db_session, order_id)).status == "pending"


async def test_verify_rejects_signature_for_a_different_order(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    wrong = _checkout_signature("order_someone_elses", "pay_123")
    assert scenario.verify(order_id, "pay_123", wrong).status_code == 400
    assert (await _event(db_session, scenario.event_id)).status == "pending"


async def test_verify_activates_event_and_sets_expiry(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order(["qr_2_days"]).json()["orderId"]
    res = scenario.verify(order_id, "pay_ok", _checkout_signature(order_id, "pay_ok"))
    assert res.status_code == status.HTTP_200_OK, res.text
    body = res.json()
    assert body["status"] == "success"
    assert body["eventStatus"] == "active"
    assert body["razorpayPaymentId"] == "pay_ok"

    event = await _event(db_session, scenario.event_id)
    assert event.status == "active"
    now = datetime.now(timezone.utc)
    assert event.storage_expires_at is not None and event.upload_expires_at is not None
    assert abs(event.storage_expires_at - (now + timedelta(days=30))) < timedelta(minutes=5)
    # basic = 7 upload days + 2 from the add-on
    assert abs(event.upload_expires_at - (now + timedelta(days=9))) < timedelta(minutes=5)


async def test_verify_is_idempotent(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order(["qr_2_days"]).json()["orderId"]
    sig = _checkout_signature(order_id, "pay_ok")
    assert scenario.verify(order_id, "pay_ok", sig).status_code == 200
    first = (await _event(db_session, scenario.event_id)).upload_expires_at

    assert scenario.verify(order_id, "pay_ok", sig).status_code == 200
    assert (await _event(db_session, scenario.event_id)).upload_expires_at == first


async def test_verify_only_for_the_paying_user(scenario: Scenario) -> None:
    order_id = scenario.order().json()["orderId"]
    sig = _checkout_signature(order_id, "pay_ok")
    res = scenario.verify(order_id, "pay_ok", sig, headers=scenario.other_headers)
    assert res.status_code == status.HTTP_403_FORBIDDEN


async def test_verify_unknown_order(scenario: Scenario) -> None:
    res = scenario.verify("order_nope", "pay_1", _checkout_signature("order_nope", "pay_1"))
    assert res.status_code == status.HTTP_404_NOT_FOUND


# -------------------------------------------------------------- webhook ----


async def test_webhook_rejects_bad_signature(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    body, headers = _webhook("payment.captured", order_id, "pay_w")
    headers["X-Razorpay-Signature"] = "0" * 64
    res = scenario.client.post("/api/v1/payments/webhook", content=body, headers=headers)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert (await _event(db_session, scenario.event_id)).status == "pending"


async def test_webhook_requires_signature_header(scenario: Scenario) -> None:
    res = scenario.client.post("/api/v1/payments/webhook", content=b"{}")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


async def test_webhook_captured_activates_event_idempotently(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    body, headers = _webhook("payment.captured", order_id, "pay_w")

    for _ in range(2):
        res = scenario.client.post(
            "/api/v1/payments/webhook", content=body, headers=headers
        )
        assert res.status_code == status.HTTP_200_OK

    assert (await _event(db_session, scenario.event_id)).status == "active"
    payment = await _payment(db_session, order_id)
    assert payment.status == "success"
    assert payment.razorpay_payment_id == "pay_w"


async def test_webhook_failed_does_not_activate(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    body, headers = _webhook("payment.failed", order_id, "pay_f")
    res = scenario.client.post("/api/v1/payments/webhook", content=body, headers=headers)
    assert res.status_code == status.HTTP_200_OK
    assert (await _payment(db_session, order_id)).status == "failed"
    assert (await _event(db_session, scenario.event_id)).status == "pending"


async def test_webhook_does_not_downgrade_a_successful_payment(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    scenario.verify(order_id, "pay_ok", _checkout_signature(order_id, "pay_ok"))
    body, headers = _webhook("payment.failed", order_id, "pay_late")
    scenario.client.post("/api/v1/payments/webhook", content=body, headers=headers)
    assert (await _payment(db_session, order_id)).status == "success"


async def test_webhook_unknown_order_is_acknowledged(scenario: Scenario) -> None:
    body, headers = _webhook("payment.captured", "order_not_ours", "pay_x")
    res = scenario.client.post("/api/v1/payments/webhook", content=body, headers=headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["status"] == "unknown_order"


# ------------------------------------------------------- closed bypasses ----


async def test_client_cannot_mark_payment_successful(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    order_id = scenario.order().json()["orderId"]
    payment = await _payment(db_session, order_id)

    attempts = [
        scenario.client.post(
            f"/api/v1/payments/events/{scenario.event_id}/status",
            json={"status": "success"},
            headers=scenario.host_headers,
        ),
        scenario.client.patch(
            f"/api/v1/payments/{payment.id}/status",
            json={"status": "success"},
            headers=scenario.host_headers,
        ),
        scenario.client.post(
            "/api/v1/payments",
            json={"eventId": str(scenario.event_id), "plan": "basic", "amount": 0},
            headers=scenario.host_headers,
        ),
    ]
    for attempt in attempts:
        assert attempt.status_code in (404, 405), attempt.text
    assert (await _event(db_session, scenario.event_id)).status == "pending"


async def test_host_cannot_activate_or_change_plan_via_event_update(
    scenario: Scenario, db_session: AsyncSession
) -> None:
    for body in ({"status": "active"}, {"plan": "premium"}):
        res = scenario.client.patch(
            f"/api/v1/events/{scenario.event_id}",
            json=body,
            headers=scenario.host_headers,
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.text

    event = await _event(db_session, scenario.event_id)
    assert event.status == "pending"
    assert event.plan == "basic"


async def test_host_can_still_edit_event_details(scenario: Scenario) -> None:
    res = scenario.client.patch(
        f"/api/v1/events/{scenario.event_id}",
        json={"name": "Renamed", "city": "Pune"},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["name"] == "Renamed"


async def test_create_event_rejects_unknown_plan(scenario: Scenario) -> None:
    res = scenario.client.post(
        "/api/v1/events",
        json={"name": "Bad", "plan": "platinum-unlimited"},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


async def test_get_event_payment_still_works(scenario: Scenario) -> None:
    scenario.order()
    res = scenario.client.get(
        f"/api/v1/payments/events/{scenario.event_id}", headers=scenario.host_headers
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["plan"] == "basic"
    assert res.json()["eventStatus"] == "pending"
