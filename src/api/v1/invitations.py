"""Digital invitations: draft, update, slug check, photos, order, list, public read.

This router handles the owner's CRUD surface, photo uploads, the Razorpay order for
publishing, and the unauthenticated public read of a published page. Verifying the
payment and publishing happen in ``payments.py``.
"""

import asyncio
import logging
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import get_current_user, get_db
from src.config import settings
from src.core.invitations import (
    compute_expires_at,
    event_date_error,
    is_expired,
    normalize_slug,
    payment_hold_reserved_at,
    reservation_is_stale,
    slug_error,
    template_category,
)
from src.core.plans import INVITATION_PRICE_PAISE
from src.models.event import Event
from src.models.invitation import Invitation
from src.models.invitation_asset import InvitationAsset
from src.models.payment import Payment
from src.models.user import User
from src.api.v1.payments import publish_invitation
from src.schemas.payment import PaymentOrderResponse
from src.schemas.invitation import (
    MAX_GALLERY_ASSETS,
    InvitationAssetResponse,
    InvitationAssetUrls,
    InvitationCreate,
    InvitationListItem,
    InvitationOwnerResponse,
    InvitationPublicResponse,
    InvitationUpdate,
    InviteContent,
    SlugCheckResponse,
    SlugRequest,
)
from src.services import rate_limit, razorpay
from src.services.invitation_images import (
    MAX_UPLOAD_BYTES,
    ImageRejected,
    asset_object_key,
    process_image,
)
from src.services.media_urls import public_url
from src.services.moderation import ModerationService
from src.services.storage import R2StorageService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["invitations"])

# The public page may be cached briefly by browsers and the CDN. Kept short so a
# takedown, an edit or an expiry shows up quickly.
PUBLIC_CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=300"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found."
    )


async def _get_owned(
    db: AsyncSession, invitation_id: uuid.UUID, user: User, *, lock: bool = False
) -> Invitation:
    """Load an invitation the user owns. Someone else's invitation looks like a 404.

    ``lock=True`` takes a row lock until the transaction ends, so two uploads cannot
    both pass the photo-count check.
    """
    query = select(Invitation).where(Invitation.id == invitation_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(query)
    invitation = result.scalar_one_or_none()
    if invitation is None or invitation.owner_id != user.id:
        raise _not_found()
    return invitation


async def _slug_holder(db: AsyncSession, slug: str) -> Invitation | None:
    result = await db.execute(select(Invitation).where(Invitation.slug == slug))
    return result.scalar_one_or_none()


def _hold_until(invitation: Invitation) -> datetime:
    """The `slug_reserved_at` to store: a longer hold once an order is open."""
    if invitation.status == "pending_payment":
        return payment_hold_reserved_at(_now())
    return _now()


def _slug_taken(holder: Invitation | None, requester_id: uuid.UUID | None) -> bool:
    """Is ``holder`` blocking a name? A stale unpaid reservation does not block."""
    if holder is None:
        return False
    if requester_id is not None and holder.id == requester_id:
        return False
    return not reservation_is_stale(holder.status, holder.slug_reserved_at, _now())


async def _load_assets(
    db: AsyncSession, invitation_id: uuid.UUID
) -> list[InvitationAsset]:
    result = await db.execute(
        select(InvitationAsset)
        .where(InvitationAsset.invitation_id == invitation_id)
        .order_by(InvitationAsset.created_at, InvitationAsset.id)
    )
    return list(result.scalars().all())


def _referenced_ids(content: dict[str, Any]) -> tuple[str | None, list[str]]:
    """The portrait id and the gallery ids a stored ``content`` points to."""
    honorees = content.get("honorees")
    portrait = honorees.get("photoAssetId") if isinstance(honorees, dict) else None
    story = content.get("story")
    gallery = story.get("galleryAssetIds") if isinstance(story, dict) else None
    return (
        str(portrait).lower() if portrait else None,
        [str(g).lower() for g in gallery] if isinstance(gallery, list) else [],
    )


def _asset_urls(
    content: dict[str, Any], assets: list[InvitationAsset]
) -> InvitationAssetUrls:
    """Resolve the ids in ``content`` to public URLs. An id with no photo is skipped."""
    by_id = {str(a.id): a for a in assets}
    portrait_id, gallery_ids = _referenced_ids(content)
    portrait = by_id.get(portrait_id) if portrait_id else None
    return InvitationAssetUrls(
        photo_url=(
            public_url(portrait.object_key)
            if portrait is not None and portrait.kind == "portrait"
            else None
        ),
        gallery_urls=[
            public_url(by_id[g].object_key)
            for g in gallery_ids
            if g in by_id and by_id[g].kind == "gallery"
        ],
    )


async def _owner_response(
    db: AsyncSession, invitation: Invitation
) -> InvitationOwnerResponse:
    assets = await _load_assets(db, invitation.id)
    return _to_owner_response(
        invitation, _asset_urls(dict(invitation.content or {}), assets)
    )


def _to_owner_response(
    invitation: Invitation, assets: InvitationAssetUrls | None = None
) -> InvitationOwnerResponse:
    return InvitationOwnerResponse(
        id=invitation.id,
        template_id=invitation.template_id,
        slug=invitation.slug,
        status=invitation.status,
        language=invitation.language,
        event_date=invitation.event_date,
        event_id=invitation.event_id,
        show_gallery_pin=invitation.show_gallery_pin,
        published_at=invitation.published_at,
        expires_at=invitation.expires_at,
        created_at=invitation.created_at,
        updated_at=invitation.updated_at,
        content=dict(invitation.content or {}),
        assets=assets or InvitationAssetUrls(),
    )


def _dump_content(content: InviteContent) -> dict[str, Any]:
    """Serialise to the camelCase JSON the UI reads. None values are dropped."""
    return content.model_dump(mode="json", by_alias=True, exclude_none=True)


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail
    )


def _check_category(template_id: str, content: InviteContent) -> None:
    if content.event_category != template_category(template_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The content type does not match the template.",
        )


async def _check_asset_refs(
    db: AsyncSession, invitation_id: uuid.UUID | None, content: InviteContent
) -> None:
    """Every photo id in the content must be a photo of this same invitation.

    Without this an owner could point their page at somebody else's photo by guessing
    or copying an id. A brand-new draft has no photos yet, so it can name none.
    """
    portrait_id, gallery_ids = _referenced_ids(_dump_content(content))
    if portrait_id is None and not gallery_ids:
        return
    assets = await _load_assets(db, invitation_id) if invitation_id else []
    kinds = {str(a.id): a.kind for a in assets}
    if portrait_id is not None and kinds.get(portrait_id) != "portrait":
        raise _unprocessable("The portrait photo was not found. Upload it again.")
    for gallery_id in gallery_ids:
        if kinds.get(gallery_id) != "gallery":
            raise _unprocessable("A gallery photo was not found. Upload it again.")


async def _validate_event_link(
    db: AsyncSession, event_id: uuid.UUID, user: User
) -> Event:
    """The linked gallery event must be the user's own and active."""
    result = await db.execute(select(Event).where(Event.id == event_id))
    event = result.scalar_one_or_none()
    if event is None or event.host_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Event not found."
        )
    if (event.status or "pending") != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only an active event can be linked.",
        )
    return event


def _check_event_date(event_date: date, invitation: Invitation) -> None:
    """The 1-year cap is measured from publishing once paid, and from now before."""
    anchor = invitation.published_at or _now()
    error = event_date_error(event_date, anchor)
    if error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=error
        )


@router.post(
    "", response_model=InvitationOwnerResponse, status_code=status.HTTP_201_CREATED
)
async def create_invitation(
    body: InvitationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> InvitationOwnerResponse:
    """Create a draft from a template. The slug and payment come later."""
    if body.content is not None:
        _check_category(body.template_id, body.content)
        await _check_asset_refs(db, None, body.content)

    invitation = Invitation(
        owner_id=current_user.id,
        template_id=body.template_id,
        language=body.language,
        status="draft",
        content=_dump_content(body.content) if body.content is not None else {},
    )
    db.add(invitation)
    await db.commit()
    await db.refresh(invitation)
    return await _owner_response(db, invitation)


@router.get("", response_model=list[InvitationListItem])
async def list_invitations(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[InvitationListItem]:
    result = await db.execute(
        select(Invitation)
        .where(Invitation.owner_id == current_user.id)
        .order_by(Invitation.created_at.desc())
    )
    return [InvitationListItem.model_validate(row) for row in result.scalars().all()]


# NOTE: the fixed paths below ("slug-check", "public/...") are declared before
# "/{invitation_id}" so they are not read as an id.


@router.get("/slug-check", response_model=SlugCheckResponse)
async def check_slug(
    slug: str = Query(..., max_length=100),
    invitation_id: uuid.UUID | None = Query(None, alias="invitationId"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SlugCheckResponse:
    """Is this name free? Rate-limited, because the editor calls it while typing."""
    attempts = await rate_limit.hit(
        f"slug_check:{current_user.id}", settings.SLUG_CHECK_RATE_WINDOW_SECONDS
    )
    if attempts is not None and attempts > settings.SLUG_CHECK_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many checks. Please wait a moment.",
            headers={"Retry-After": str(settings.SLUG_CHECK_RATE_WINDOW_SECONDS)},
        )

    normalized = normalize_slug(slug)
    reason = slug_error(normalized)
    if reason:
        return SlugCheckResponse(slug=normalized, available=False, reason=reason)

    holder = await _slug_holder(db, normalized)
    if _slug_taken(holder, invitation_id):
        return SlugCheckResponse(
            slug=normalized, available=False, reason="This name is already taken."
        )
    return SlugCheckResponse(slug=normalized, available=True)


@router.get("/public/{slug}", response_model=InvitationPublicResponse)
async def get_public_invitation(
    slug: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> InvitationPublicResponse:
    """The page behind /i/<slug>. Anyone with the link can read it.

    404 for every case where the visitor must see nothing: unknown name, not
    published, taken down, or expired (even before the cleanup job runs).
    """
    result = await db.execute(
        select(Invitation).where(Invitation.slug == normalize_slug(slug))
    )
    invitation = result.scalar_one_or_none()
    if (
        invitation is None
        or invitation.status != "published"
        or is_expired(invitation.expires_at, _now())
    ):
        raise _not_found()

    gallery_event_slug: str | None = None
    gallery_pin: str | None = None
    if invitation.event_id is not None:
        event_result = await db.execute(
            select(Event).where(Event.id == invitation.event_id)
        )
        event = event_result.scalar_one_or_none()
        # An event that was paused or ended after linking is simply not shown.
        if event is not None and (event.status or "pending") == "active":
            gallery_event_slug = event.slug
            if invitation.show_gallery_pin:
                gallery_pin = event.guest_pin

    content = dict(invitation.content or {})
    # The link and the PIN come from the event, never from stored content.
    gallery = dict(content.get("yaadeinGallery") or {})
    gallery["enabled"] = gallery_event_slug is not None and bool(gallery.get("enabled"))
    gallery["eventSlug"] = gallery_event_slug or ""
    gallery["showPin"] = gallery_pin is not None
    gallery.pop("guestPin", None)
    if gallery_pin is not None:
        gallery["guestPin"] = gallery_pin
    content["yaadeinGallery"] = gallery

    assets = await _load_assets(db, invitation.id)

    response.headers["Cache-Control"] = PUBLIC_CACHE_CONTROL
    return InvitationPublicResponse(
        template_id=invitation.template_id,
        slug=invitation.slug or "",
        language=invitation.language,
        expires_at=invitation.expires_at,
        content=content,
        assets=_asset_urls(content, assets),
        gallery_event_slug=gallery_event_slug,
        gallery_pin=gallery_pin,
    )


@router.get("/{invitation_id}", response_model=InvitationOwnerResponse)
async def get_invitation(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> InvitationOwnerResponse:
    return await _owner_response(db, await _get_owned(db, invitation_id, current_user))


@router.patch("/{invitation_id}", response_model=InvitationOwnerResponse)
async def update_invitation(
    invitation_id: uuid.UUID,
    body: InvitationUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> InvitationOwnerResponse:
    """Change content, language, date, event link or the PIN switch.

    Only the fields that are sent change. The template, slug, status and expiry
    cannot be changed here.
    """
    invitation = await _get_owned(db, invitation_id, current_user)
    sent = body.model_fields_set

    if invitation.status == "unpublished":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This invitation was taken down and cannot be edited.",
        )

    if "content" in sent and body.content is not None:
        _check_category(invitation.template_id, body.content)
        await _check_asset_refs(db, invitation.id, body.content)
        invitation.content = _dump_content(body.content)

    if "language" in sent and body.language is not None:
        invitation.language = body.language

    if "event_date" in sent:
        if body.event_date is not None:
            _check_event_date(body.event_date, invitation)
        invitation.event_date = body.event_date
        if invitation.status == "published" and body.event_date is not None:
            # A later date extends the page, an earlier one shortens it.
            invitation.expires_at = compute_expires_at(body.event_date)

    if "event_id" in sent:
        if body.event_id is not None:
            await _validate_event_link(db, body.event_id, current_user)
        invitation.event_id = body.event_id

    if "show_gallery_pin" in sent and body.show_gallery_pin is not None:
        invitation.show_gallery_pin = body.show_gallery_pin

    await db.commit()
    await db.refresh(invitation)
    return await _owner_response(db, invitation)


@router.put("/{invitation_id}/slug", response_model=InvitationOwnerResponse)
async def set_slug(
    invitation_id: uuid.UUID,
    body: SlugRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> InvitationOwnerResponse:
    """Claim the public name. It is held for a short time until payment (B5)."""
    invitation = await _get_owned(db, invitation_id, current_user)

    if invitation.status in ("published", "unpublished"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The name cannot be changed after the invitation is published.",
        )

    if invitation.slug == body.slug:
        invitation.slug_reserved_at = _hold_until(invitation)
        await db.commit()
        await db.refresh(invitation)
        return await _owner_response(db, invitation)

    holder = await _slug_holder(db, body.slug)
    if holder is not None and holder.id != invitation.id:
        if _slug_taken(holder, invitation.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This name is already taken.",
            )
        # The previous holder never paid and its hold lapsed: take the name.
        holder.slug = None
        holder.slug_reserved_at = None
        holder.status = "draft"
        await db.flush()

    invitation.slug = body.slug
    invitation.slug_reserved_at = _hold_until(invitation)
    try:
        await db.commit()
    except IntegrityError:
        # Two people claimed the same free name at the same moment.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This name is already taken."
        )
    await db.refresh(invitation)
    return await _owner_response(db, invitation)


@router.post(
    "/{invitation_id}/order",
    response_model=PaymentOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_invitation_order(
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PaymentOrderResponse:
    """Create the Razorpay order that publishes this invitation (flat price).

    The price is set here and never taken from the client. The page goes live when
    the payment is verified or the webhook arrives (``payments.py``).
    """
    invitation = await _get_owned(db, invitation_id, current_user)

    if invitation.status in ("published", "unpublished"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This invitation is already published or was taken down.",
        )
    if not invitation.slug:
        raise _unprocessable("Choose a name for your link before paying.")
    if invitation.event_date is None:
        raise _unprocessable("Set the event date before paying.")
    date_problem = event_date_error(invitation.event_date, _now())
    if date_problem:
        raise _unprocessable(date_problem)
    try:
        content = InviteContent.model_validate(invitation.content or {})
    except ValidationError:
        raise _unprocessable("Complete the invitation details before paying.")
    _check_category(invitation.template_id, content)

    # Paid already but never published (the name was lost while paying, say): publish
    # now that the owner has fixed it, instead of charging a second time.
    paid_result = await db.execute(
        select(Payment.id).where(
            Payment.invitation_id == invitation.id, Payment.status == "success"
        )
    )
    if paid_result.first() is not None:
        if not publish_invitation(invitation, _now()):
            raise _unprocessable(
                "Payment was received, but the invitation cannot be published yet."
            )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You have already paid. Your invitation is now published.",
        )

    # One open order per invitation: a second tab or a retry gets the same order
    # back, so the buyer can never be charged twice for one page.
    open_result = await db.execute(
        select(Payment)
        .where(
            Payment.invitation_id == invitation.id,
            Payment.status == "pending",
            Payment.order_id.is_not(None),
        )
        .order_by(Payment.created_at.desc())
    )
    payment = open_result.scalars().first()

    if payment is None:
        payment = Payment(
            user_id=current_user.id,
            invitation_id=invitation.id,
            plan="invitation",
            status="pending",
        )
        db.add(payment)
        await db.flush()
        try:
            order = await razorpay.create_order(
                amount_paise=INVITATION_PRICE_PAISE,
                receipt=f"pay_{payment.id.hex}",
                notes={
                    "invitation_id": str(invitation.id),
                    "payment_id": str(payment.id),
                },
            )
        except razorpay.RazorpayNotConfiguredError:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Payments are not configured.",
            )
        except razorpay.RazorpayApiError:
            logger.exception(
                "Razorpay order creation failed for invitation %s", invitation.id
            )
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not create the payment order. Please try again.",
            )
        payment.amount = Decimal(INVITATION_PRICE_PAISE) / 100
        payment.order_id = str(order["id"])

    # Hold the name for the whole payment window, not just the editing window.
    invitation.status = "pending_payment"
    invitation.slug_reserved_at = payment_hold_reserved_at(_now())
    await db.commit()

    return PaymentOrderResponse(
        payment_id=payment.id,
        order_id=str(payment.order_id),
        amount_paise=INVITATION_PRICE_PAISE,
        key_id=settings.RAZORPAY_KEY_ID or "",
    )


def _store_photo(data: bytes, object_key: str) -> None:
    R2StorageService().upload_bytes(data, object_key, "image/webp")


def _remove_photos(object_keys: list[str]) -> None:
    storage = R2StorageService()
    for key in object_keys:
        storage.delete_object(key)


def _without_photo_refs(content: dict[str, Any], asset_id: str) -> dict[str, Any]:
    """A copy of ``content`` with every reference to ``asset_id`` taken out."""
    cleaned = dict(content)
    honorees = cleaned.get("honorees")
    if (
        isinstance(honorees, dict)
        and str(honorees.get("photoAssetId", "")).lower() == asset_id
    ):
        cleaned["honorees"] = {k: v for k, v in honorees.items() if k != "photoAssetId"}
    story = cleaned.get("story")
    if isinstance(story, dict) and isinstance(story.get("galleryAssetIds"), list):
        cleaned["story"] = {
            **story,
            "galleryAssetIds": [
                g for g in story["galleryAssetIds"] if str(g).lower() != asset_id
            ],
        }
    return cleaned


@router.post(
    "/{invitation_id}/assets",
    response_model=InvitationAssetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_asset(
    invitation_id: uuid.UUID,
    kind: Literal["portrait", "gallery"] = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> InvitationAssetResponse:
    """Upload one photo. A new portrait replaces the old one.

    The photo is checked and converted on the server (type from the bytes, pixel cap,
    metadata removed, WebP), moderated, and stored. The response gives the photo's id;
    the editor then saves that id in the content (``honorees.photoAssetId`` or
    ``story.galleryAssetIds``).
    """
    attempts = await rate_limit.hit(
        f"invitation_upload:{current_user.id}",
        settings.INVITATION_UPLOAD_RATE_WINDOW_SECONDS,
    )
    if attempts is not None and attempts > settings.INVITATION_UPLOAD_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many uploads. Please try again in a few minutes.",
            headers={
                "Retry-After": str(settings.INVITATION_UPLOAD_RATE_WINDOW_SECONDS)
            },
        )

    # Locked until the commit below, so two uploads cannot both pass the count checks.
    invitation = await _get_owned(db, invitation_id, current_user, lock=True)
    if invitation.status == "unpublished":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This invitation was taken down and cannot be edited.",
        )

    existing = await _load_assets(db, invitation.id)
    old_portraits = [a for a in existing if a.kind == "portrait"]
    if (
        kind == "gallery"
        and sum(a.kind == "gallery" for a in existing) >= MAX_GALLERY_ASSETS
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You can add up to {MAX_GALLERY_ASSETS} gallery photos.",
        )
    total = (
        await db.execute(
            select(func.count())
            .select_from(InvitationAsset)
            .join(Invitation, Invitation.id == InvitationAsset.invitation_id)
            .where(Invitation.owner_id == current_user.id)
        )
    ).scalar_one()
    if total >= settings.INVITATION_ASSETS_PER_USER_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You have reached the photo limit for your account.",
        )

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    try:
        # Decoding and resizing are CPU work: keep them off the event loop.
        photo = await asyncio.to_thread(process_image, data)
    except ImageRejected as exc:
        status_code = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if len(data) > MAX_UPLOAD_BYTES
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        raise HTTPException(status_code=status_code, detail=str(exc)) from None

    # Fails closed: if the check cannot run, the photo is not accepted.
    try:
        safe = await asyncio.to_thread(ModerationService().is_image_safe, photo.jpeg)
    except Exception:
        logger.exception("Photo moderation failed for invitation %s", invitation.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We could not check this photo right now. Please try again.",
        ) from None
    if not safe:
        raise _unprocessable("This photo cannot be used. Please choose another one.")

    asset_id = uuid.uuid4()
    object_key = asset_object_key(invitation.id, asset_id)
    try:
        await asyncio.to_thread(_store_photo, photo.webp, object_key)
    except Exception:
        logger.exception(
            "Photo upload to storage failed for invitation %s", invitation.id
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not save the photo. Please try again.",
        ) from None

    asset = InvitationAsset(
        id=asset_id,
        invitation_id=invitation.id,
        kind=kind,
        object_key=object_key,
        width=photo.width,
        height=photo.height,
        size_bytes=len(photo.webp),
    )
    replaced_keys: list[str] = []
    try:
        db.add(asset)
        # A photo upload counts as an edit: it keeps an abandoned-draft purge away.
        invitation.updated_at = _now()
        if kind == "portrait":
            for old in old_portraits:
                replaced_keys.append(old.object_key)
                await db.delete(old)
        await db.commit()
    except Exception:
        await db.rollback()
        await asyncio.to_thread(_remove_photos, [object_key])
        raise

    # The old portrait is deleted only once the new one is safely recorded.
    if replaced_keys:
        await asyncio.to_thread(_remove_photos, replaced_keys)

    return InvitationAssetResponse(
        id=asset.id,
        kind=kind,
        url=public_url(object_key),
        width=photo.width,
        height=photo.height,
    )


@router.delete(
    "/{invitation_id}/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_asset(
    invitation_id: uuid.UUID,
    asset_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Delete one photo, and take it out of the invitation's content."""
    invitation = await _get_owned(db, invitation_id, current_user, lock=True)
    if invitation.status == "unpublished":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This invitation was taken down and cannot be edited.",
        )
    result = await db.execute(
        select(InvitationAsset).where(
            InvitationAsset.id == asset_id,
            InvitationAsset.invitation_id == invitation.id,
        )
    )
    asset = result.scalar_one_or_none()
    if asset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found."
        )

    object_key = asset.object_key
    invitation.content = _without_photo_refs(
        dict(invitation.content or {}), str(asset.id)
    )
    await db.delete(asset)
    await db.commit()
    await asyncio.to_thread(_remove_photos, [object_key])
    return Response(status_code=status.HTTP_204_NO_CONTENT)
