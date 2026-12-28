from datetime import datetime
import uuid
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column
from src.models.base import Base

# Allowed values for InvitationAsset.kind (the database has a matching CHECK).
ASSET_KINDS = ("portrait", "gallery")


class InvitationAsset(Base):
    """One processed photo (WebP in R2) that belongs to an invitation.

    The invitation's ``content`` refers to a photo by this row's id, never by URL.
    """

    __tablename__ = "invitation_assets"
    __table_args__ = (Index("idx_invitation_assets_invitation_id", "invitation_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    invitation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invitations.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(
        String, nullable=False
    )  # CHECK kind IN ASSET_KINDS
    object_key: Mapped[str] = mapped_column(String, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
