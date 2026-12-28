"""Delete invitations that are past their expiry, together with their photos.

Two kinds are removed:
- a page 180 days after its event (``expires_at``). The public read already answers
  404 from that moment, so this is cleanup, not the gate;
- an unpaid ``draft`` nobody has edited for ``DRAFT_RETENTION_DAYS`` days.

A draft that has a successful payment is never removed, and neither is a
``pending_payment`` one (a late webhook could still publish it).
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from functools import partial

from sqlalchemy import and_, or_, select
from sqlalchemy.sql.elements import ColumnElement

from src.core.invitations import DRAFT_RETENTION_DAYS
from src.database import async_session_maker
from src.models.invitation import Invitation
from src.models.invitation_asset import InvitationAsset
from src.models.payment import Payment
from src.services.storage import R2StorageService
from src.workers.app import celery_app

logger = logging.getLogger(__name__)

# How many expired invitations are looked at per round trip.
BATCH_SIZE = 100


def _is_due(now: datetime) -> ColumnElement[bool]:
    """Rows to delete: an expired page, or a long-untouched unpaid draft."""
    paid = (
        select(Payment.id)
        .where(Payment.invitation_id == Invitation.id, Payment.status == "success")
        .exists()
    )
    return or_(
        and_(Invitation.expires_at.is_not(None), Invitation.expires_at <= now),
        and_(
            Invitation.status == "draft",
            Invitation.updated_at <= now - timedelta(days=DRAFT_RETENTION_DAYS),
            ~paid,
        ),
    )


async def _async_delete_expired_invitations() -> int:
    """Delete every due invitation. Returns how many were deleted.

    Each invitation is handled on its own: its photos are removed from R2 first, then
    its row (the photo rows go with it, and ``payments.invitation_id`` becomes NULL so
    the payment record is kept). If one fails it is left for the next run and the rest
    carry on.
    """
    deleted = 0
    failed: set[uuid.UUID] = set()
    storage = R2StorageService()

    while True:
        now = datetime.now(timezone.utc)
        async with async_session_maker() as session:
            query = (
                select(Invitation.id)
                .where(_is_due(now))
                .order_by(Invitation.updated_at)
                .limit(BATCH_SIZE)
            )
            if failed:
                query = query.where(Invitation.id.not_in(failed))
            ids = list((await session.execute(query)).scalars().all())
        if not ids:
            return deleted

        for invitation_id in ids:
            try:
                async with async_session_maker() as session:
                    # Skip a row someone else holds (an owner editing it right now, or
                    # a second worker). The rule is checked again under the lock, in
                    # case the owner just moved the date or edited the draft.
                    row = (
                        await session.execute(
                            select(Invitation)
                            .where(Invitation.id == invitation_id, _is_due(now))
                            .with_for_update(skip_locked=True)
                        )
                    ).scalar_one_or_none()
                    if row is None:
                        failed.add(invitation_id)  # not ours to delete this round
                        continue

                    keys = list(
                        (
                            await session.execute(
                                select(InvitationAsset.object_key).where(
                                    InvitationAsset.invitation_id == invitation_id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    # Files first. If this raises, the row stays and the next run
                    # retries, so no photo is left without a record to find it by.
                    await asyncio.to_thread(
                        partial(storage.delete_objects, keys, strict=True)
                    )
                    await session.delete(row)
                    await session.commit()
                    deleted += 1
            except Exception:
                logger.exception(
                    "Could not delete expired invitation %s", invitation_id
                )
                failed.add(invitation_id)


@celery_app.task(name="src.workers.tasks.invitations.delete_expired_invitations")
def delete_expired_invitations() -> None:
    """Daily job: remove expired pages and abandoned drafts."""
    count = asyncio.run(_async_delete_expired_invitations())
    logger.info("Deleted %d expired invitations", count)
