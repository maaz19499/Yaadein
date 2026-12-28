"""The expiry job (B6): what it deletes, what it keeps, and what happens on failure."""

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.invitation import Invitation
from src.models.invitation_asset import InvitationAsset
from src.models.payment import Payment
from src.workers.tasks.invitations import (
    _async_delete_expired_invitations,
    delete_expired_invitations,
)
from tests.api.test_events import create_test_user, delete_test_user


class FakeStorage:
    def __init__(self) -> None:
        self.objects: set[str] = set()
        self.fail = False

    def delete_objects(self, keys: list[str], *, strict: bool = False) -> None:
        if self.fail:
            raise RuntimeError("storage is down")
        self.objects.difference_update(keys)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> FakeStorage:
    fake = FakeStorage()
    monkeypatch.setattr("src.workers.tasks.invitations.R2StorageService", lambda: fake)
    return fake


@pytest.fixture
async def owner(db_session: AsyncSession) -> AsyncGenerator[uuid.UUID, None]:
    owner_id, _ = await create_test_user(db_session, "Expiry Owner", "host")
    yield owner_id
    await db_session.rollback()
    await db_session.execute(delete(Payment).where(Payment.user_id == owner_id))
    await db_session.execute(delete(Invitation).where(Invitation.owner_id == owner_id))
    await db_session.commit()
    await delete_test_user(db_session, owner_id)


def make(
    owner_id: uuid.UUID, expires_in_days: float | None, status: str = "published"
) -> Invitation:
    now = datetime.now(timezone.utc)
    return Invitation(
        owner_id=owner_id,
        template_id="wedding-hindu-phere",
        slug=f"exp-{uuid.uuid4().hex[:10]}",
        status=status,
        content={},
        expires_at=(
            None if expires_in_days is None else now + timedelta(days=expires_in_days)
        ),
    )


async def exists(db: AsyncSession, invitation_id: uuid.UUID) -> bool:
    result = await db.execute(
        select(Invitation.id)
        .where(Invitation.id == invitation_id)
        .execution_options(populate_existing=True)
    )
    return result.first() is not None


async def add_photo(
    db: AsyncSession, storage: FakeStorage, invitation_id: uuid.UUID
) -> str:
    asset = InvitationAsset(
        invitation_id=invitation_id,
        kind="gallery",
        object_key=f"invitations/{invitation_id}/images/{uuid.uuid4()}.webp",
        width=10,
        height=10,
        size_bytes=10,
    )
    db.add(asset)
    await db.commit()
    storage.objects.add(asset.object_key)
    return asset.object_key


async def test_expired_invitation_is_deleted_with_its_photos(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    expired = make(owner, -1)
    db_session.add(expired)
    await db_session.commit()
    key = await add_photo(db_session, storage, expired.id)

    assert await _async_delete_expired_invitations() >= 1

    assert not await exists(db_session, expired.id)
    assert key not in storage.objects
    left = await db_session.execute(
        select(InvitationAsset.id).where(InvitationAsset.invitation_id == expired.id)
    )
    assert left.first() is None


async def test_live_and_open_ended_invitations_are_kept(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    live = make(owner, 30)
    draft = make(owner, None, status="draft")
    db_session.add_all([live, draft])
    await db_session.commit()
    key = await add_photo(db_session, storage, draft.id)

    await _async_delete_expired_invitations()

    assert await exists(db_session, live.id)
    assert await exists(db_session, draft.id)
    assert key in storage.objects


async def test_the_payment_record_survives_with_no_invitation(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    expired = make(owner, -1)
    db_session.add(expired)
    await db_session.commit()
    payment = Payment(
        user_id=owner,
        invitation_id=expired.id,
        plan="invitation",
        status="success",
        order_id=f"order_{uuid.uuid4().hex[:12]}",
    )
    db_session.add(payment)
    await db_session.commit()

    await _async_delete_expired_invitations()

    result = await db_session.execute(
        select(Payment)
        .where(Payment.id == payment.id)
        .execution_options(populate_existing=True)
    )
    kept = result.scalar_one()
    assert kept.invitation_id is None
    assert kept.status == "success"


async def test_a_storage_failure_keeps_the_row_for_the_next_run(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    expired = make(owner, -1)
    db_session.add(expired)
    await db_session.commit()
    key = await add_photo(db_session, storage, expired.id)

    storage.fail = True
    await _async_delete_expired_invitations()
    assert await exists(db_session, expired.id)
    assert key in storage.objects

    storage.fail = False
    await _async_delete_expired_invitations()
    assert not await exists(db_session, expired.id)
    assert key not in storage.objects


async def test_one_failure_does_not_stop_the_others(
    db_session: AsyncSession,
    owner: uuid.UUID,
    storage: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = make(owner, -2), make(owner, -1)
    db_session.add_all([first, second])
    await db_session.commit()
    bad_key = await add_photo(db_session, storage, first.id)

    original = storage.delete_objects

    def flaky(keys: list[str], *, strict: bool = False) -> None:
        if bad_key in keys:
            raise RuntimeError("one bad object")
        original(keys, strict=strict)

    monkeypatch.setattr(storage, "delete_objects", flaky)
    await _async_delete_expired_invitations()

    assert await exists(db_session, first.id)
    assert not await exists(db_session, second.id)


async def test_a_row_being_edited_right_now_is_left_alone(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    from src.database import async_session_maker

    expired = make(owner, -1)
    db_session.add(expired)
    await db_session.commit()

    async with async_session_maker() as editor:
        await editor.execute(
            select(Invitation).where(Invitation.id == expired.id).with_for_update()
        )
        await _async_delete_expired_invitations()
        await editor.rollback()

    assert await exists(db_session, expired.id)
    await _async_delete_expired_invitations()
    assert not await exists(db_session, expired.id)


def aged(inv: Invitation, days: float) -> Invitation:
    """Pretend the invitation was last edited ``days`` ago."""
    inv.updated_at = datetime.now(timezone.utc) - timedelta(days=days)
    return inv


async def test_a_draft_untouched_for_over_seven_days_is_deleted_with_its_photos(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    draft = aged(make(owner, None, status="draft"), 7.1)
    db_session.add(draft)
    await db_session.commit()
    key = await add_photo(db_session, storage, draft.id)
    # add_photo commits again; set the age back, as onupdate would not touch it.
    aged(draft, 7.1)
    await db_session.commit()

    await _async_delete_expired_invitations()

    assert not await exists(db_session, draft.id)
    assert key not in storage.objects


async def test_a_draft_edited_within_seven_days_is_kept(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    recent = aged(make(owner, None, status="draft"), 6.9)
    db_session.add(recent)
    await db_session.commit()

    await _async_delete_expired_invitations()

    assert await exists(db_session, recent.id)


async def test_an_old_pending_payment_invitation_is_kept(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    # A late webhook could still publish it, so it is never purged as abandoned.
    waiting = aged(make(owner, None, status="pending_payment"), 30)
    db_session.add(waiting)
    await db_session.commit()

    await _async_delete_expired_invitations()

    assert await exists(db_session, waiting.id)


async def test_an_old_draft_with_a_successful_payment_is_kept(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    # Paid but never published (the name was lost while paying): the owner is owed it.
    paid = aged(make(owner, None, status="draft"), 30)
    db_session.add(paid)
    await db_session.commit()
    db_session.add(
        Payment(
            user_id=owner,
            invitation_id=paid.id,
            plan="invitation",
            status="success",
            order_id=f"order_{uuid.uuid4().hex[:12]}",
        )
    )
    await db_session.commit()
    aged(paid, 30)
    await db_session.commit()

    await _async_delete_expired_invitations()

    assert await exists(db_session, paid.id)


async def test_an_old_draft_with_only_a_failed_payment_is_deleted(
    db_session: AsyncSession, owner: uuid.UUID, storage: FakeStorage
) -> None:
    draft = aged(make(owner, None, status="draft"), 30)
    db_session.add(draft)
    await db_session.commit()
    db_session.add(
        Payment(
            user_id=owner,
            invitation_id=draft.id,
            plan="invitation",
            status="failed",
            order_id=f"order_{uuid.uuid4().hex[:12]}",
        )
    )
    await db_session.commit()
    aged(draft, 30)
    await db_session.commit()

    await _async_delete_expired_invitations()

    assert not await exists(db_session, draft.id)


async def test_nothing_to_do_is_fine(storage: FakeStorage) -> None:
    await _async_delete_expired_invitations()  # must not raise


def test_task_is_registered_and_scheduled() -> None:
    from src.workers.app import celery_app

    name = "src.workers.tasks.invitations.delete_expired_invitations"
    assert delete_expired_invitations.name == name
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert name in scheduled
    assert "src.workers.tasks.invitations" in celery_app.conf.include
