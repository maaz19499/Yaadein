from datetime import date, datetime
import uuid
from typing import Any
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from src.models.base import Base

# Allowed values for Invitation.status (the database has a matching CHECK).
INVITATION_STATUSES = ("draft", "pending_payment", "published", "unpublished")


class Invitation(Base):
    """A customer's digital invitation: a template id plus text-only content."""

    __tablename__ = "invitations"
    __table_args__ = (
        # A name can be held by only one invitation. NULL slugs do not conflict.
        Index("uq_invitations_slug", "slug", unique=True),
        Index("idx_invitations_owner_id", "owner_id"),
        Index("idx_invitations_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    template_id: Mapped[str] = mapped_column(String, nullable=False)
    slug: Mapped[str | None] = mapped_column(String, nullable=True)
    slug_reserved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String, nullable=False, default="draft", server_default="draft"
    )  # CHECK status IN INVITATION_STATUSES
    # Text-only content mirroring the UI's InviteData. Images are stored as asset ids.
    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    language: Mapped[str] = mapped_column(
        String, nullable=False, default="en", server_default="en"
    )
    event_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("events.id", ondelete="SET NULL"), nullable=True
    )
    show_gallery_pin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
