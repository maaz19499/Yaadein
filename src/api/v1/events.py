import base64
from datetime import datetime, timedelta, timezone
import re
import uuid
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import (
    Viewer,
    authorize_event_viewer,
    get_current_user,
    get_db,
    get_optional_user,
    get_viewer,
)
from src.config import settings
from src.core.plans import get_plan
from src.models.album import Album, AlbumMedia
from src.models.event import Event
from src.models.guest import Guest
from src.models.media import Media
from src.models.face import FaceConsent, FaceEmbedding
from src.models.payment import Payment
from src.models.user import User
from src.schemas.album import AlbumResponse
from src.schemas.event import (
    EventCreate,
    EventMediaStatsResponse,
    EventPinAuthRequest,
    EventPinAuthResponse,
    EventPublicResponse,
    EventQRResponse,
    EventResponse,
    EventUpdate,
    MediaCategoryStats,
)
from src.schemas.media import FaceSearchResponse, GalleryResponse
from src.services import rate_limit
from src.services.albums import album_media_condition
from src.services.face import FaceEmbeddingService
from src.services.guest_pin import check_event_pin
from src.services.media_urls import media_to_response

router = APIRouter(tags=["events"])

FACE_SEARCH_MAX_IMAGE_BYTES = 10 * 1024 * 1024
FACE_SEARCH_MAX_RESULTS = 50


def _can_manage(event: Event, user: User | None) -> bool:
    return user is not None and (user.id == event.host_id or user.role == "admin")


async def _resolve_event(db: AsyncSession, id_or_slug: str) -> Event:
    event: Event | None = None
    try:
        event_uuid = uuid.UUID(id_or_slug)
        result = await db.execute(select(Event).where(Event.id == event_uuid))
        event = result.scalar_one_or_none()
    except ValueError:
        pass

    if not event:
        result = await db.execute(select(Event).where(Event.slug == id_or_slug))
        event = result.scalar_one_or_none()

    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )
    return event


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^\w\s-]", "", text).strip().lower()
    return re.sub(r"[-\s]+", "-", cleaned)


async def _get_event_counts(
    db: AsyncSession, event_id: uuid.UUID
) -> tuple[int, int, int]:
    """Get aggregated photo count, video count, and guest count for an event."""
    media_res = await db.execute(
        select(Media.type, func.count(Media.id))
        .where(Media.event_id == event_id, Media.status == "visible")
        .group_by(Media.type)
    )
    media_counts = dict(media_res.all())
    photo_count = media_counts.get("image", 0) + media_counts.get("photo", 0)
    video_count = media_counts.get("video", 0)

    guest_res = await db.execute(
        select(func.count(Guest.guest_session_id)).where(Guest.event_id == event_id)
    )
    guest_count = guest_res.scalar() or 0

    return photo_count, video_count, guest_count


async def _get_counts_for_events(
    db: AsyncSession, event_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int, int]]:
    """Photo, video and guest counts for many events in two grouped queries."""
    if not event_ids:
        return {}

    media_rows = await db.execute(
        select(Media.event_id, Media.type, func.count(Media.id))
        .where(Media.event_id.in_(event_ids), Media.status == "visible")
        .group_by(Media.event_id, Media.type)
    )
    photos: dict[uuid.UUID, int] = {}
    videos: dict[uuid.UUID, int] = {}
    for event_id, media_type, count in media_rows.all():
        target = videos if media_type == "video" else photos
        target[event_id] = target.get(event_id, 0) + count

    guest_rows = await db.execute(
        select(Guest.event_id, func.count(Guest.guest_session_id))
        .where(Guest.event_id.in_(event_ids))
        .group_by(Guest.event_id)
    )
    guests = {event_id: count for event_id, count in guest_rows.all()}

    return {
        event_id: (
            photos.get(event_id, 0),
            videos.get(event_id, 0),
            guests.get(event_id, 0),
        )
        for event_id in event_ids
    }

def _build_event_response(
    event: Event,
    photo_count: int = 0,
    video_count: int = 0,
    guest_count: int = 0,
    include_pin: bool = False,
) -> EventResponse:
    face_search = bool(event.face_search_enabled)
    return EventResponse(
        id=event.id,
        host_id=event.host_id,
        slug=event.slug,
        name=event.name or event.slug,
        type=event.type or ("wedding" if event.is_wedding else "other"),
        date=event.date,
        city=event.city,
        cover_photo_url=event.cover_photo_url,
        status=event.status or "active",
        plan=event.plan or "starter",
        photo_count=photo_count,
        video_count=video_count,
        guest_count=guest_count,
        storage_expires_at=event.storage_expires_at,
        upload_expires_at=event.upload_expires_at,
        expires_at=event.storage_expires_at,
        face_clustered=event.face_clustered,
        face_search_enabled=face_search,
        enable_face_search=face_search,
        is_wedding=event.is_wedding,
        share_url=f"/e/{event.slug}",
        guest_pin=event.guest_pin if include_pin else None,
        has_pin=bool(event.guest_pin),
        created_at=event.created_at,
    )


@router.post("", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
async def create_event(
    event_in: EventCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EventResponse:
    if current_user.role not in ("host", "photographer", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only hosts, photographers, and admins can create events.",
        )

    # Determine slug
    if event_in.slug:
        slug = _slugify(event_in.slug)
    elif event_in.name:
        base_slug = _slugify(event_in.name)
        suffix = uuid.uuid4().hex[:6]
        slug = f"{base_slug}-{suffix}" if base_slug else f"event-{suffix}"
    else:
        slug = f"event-{uuid.uuid4().hex[:8]}"

    # Check for unique slug
    result = await db.execute(select(Event).where(Event.slug == slug))
    if result.scalar_one_or_none():
        slug = f"{slug}-{uuid.uuid4().hex[:4]}"

    now = datetime.now(timezone.utc)
    try:
        plan = get_plan(event_in.plan)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown plan '{event_in.plan}'.",
        )
    plan_tier = plan.code
    storage_days = plan.storage_days
    upload_days = plan.upload_days
    initial_status = "active" if plan.is_free else "pending"

    face_search = (
        event_in.enable_face_search
        if event_in.enable_face_search is not None
        else bool(event_in.face_search_enabled)
    )
    is_wedding = (
        event_in.is_wedding
        if event_in.is_wedding is not None
        else (event_in.type == "wedding")
    )

    event = Event(
        host_id=current_user.id,
        slug=slug,
        name=event_in.name,
        type=event_in.type or ("wedding" if is_wedding else "other"),
        date=event_in.date,
        city=event_in.city,
        cover_photo_url=event_in.cover_photo_url,
        status=initial_status,
        plan=plan_tier,
        face_search_enabled=face_search,
        storage_expires_at=now + timedelta(days=storage_days),
        upload_expires_at=now + timedelta(days=upload_days),
        is_wedding=is_wedding,
        guest_pin=event_in.guest_pin,
        created_at=now,
    )
    db.add(event)
    await db.flush()

    # If the event requires payment (status is pending), create a pending payment record
    if initial_status == "pending":
        payment = Payment(
            user_id=current_user.id,
            event_id=event.id,
            plan=plan_tier,
            status="pending",
        )
        db.add(payment)

    await db.commit()
    await db.refresh(event)

    return _build_event_response(event, 0, 0, 0, include_pin=True)


@router.get("", response_model=list[EventResponse])
async def list_events(
    host_id: uuid.UUID | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[EventResponse]:
    target_host_id = host_id if host_id is not None else current_user.id

    if target_host_id != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view events for this host.",
        )

    result = await db.execute(
        select(Event)
        .where(Event.host_id == target_host_id)
        .order_by(Event.created_at.desc())
    )
    events = list(result.scalars().all())

    counts = await _get_counts_for_events(db, [e.id for e in events])
    return [
        _build_event_response(e, *counts.get(e.id, (0, 0, 0)), include_pin=True)
        for e in events
    ]


@router.get("/slug/{slug}", response_model=EventPublicResponse)
async def get_event_by_slug(
    slug: str,
    db: AsyncSession = Depends(get_db),
) -> EventPublicResponse:
    result = await db.execute(select(Event).where(Event.slug == slug))
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )
    face_search = bool(event.face_search_enabled)
    return EventPublicResponse(
        id=event.id,
        slug=event.slug,
        name=event.name,
        type=event.type,
        date=event.date,
        city=event.city,
        cover_photo_url=event.cover_photo_url,
        status=event.status or "active",
        plan=event.plan,
        face_search_enabled=face_search,
        enable_face_search=face_search,
        is_wedding=event.is_wedding,
        share_url=f"/e/{event.slug}",
        has_pin=bool(event.guest_pin),
    )


@router.get("/{id_or_slug}", response_model=EventResponse)
async def get_event(
    id_or_slug: str,
    current_user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> EventResponse:
    event: Event | None = None
    try:
        event_uuid = uuid.UUID(id_or_slug)
        result = await db.execute(select(Event).where(Event.id == event_uuid))
        event = result.scalar_one_or_none()
    except ValueError:
        pass

    if not event:
        result = await db.execute(select(Event).where(Event.slug == id_or_slug))
        event = result.scalar_one_or_none()

    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    p_count, v_count, g_count = await _get_event_counts(db, event.id)
    return _build_event_response(
        event, p_count, v_count, g_count, include_pin=_can_manage(event, current_user)
    )


def format_bytes(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    unit_index = 0
    size = float(size_bytes)
    while size >= 1024.0 and unit_index < len(units) - 1:
        size /= 1024.0
        unit_index += 1
    if unit_index == 0:
        return f"{int(size)} {units[unit_index]}"
    return f"{size:.2f} {units[unit_index]}"


@router.get("/{id_or_slug}/stats", response_model=EventMediaStatsResponse)
@router.get("/{id_or_slug}/media-summary", response_model=EventMediaStatsResponse)
@router.get("/{id_or_slug}/storage-usage", response_model=EventMediaStatsResponse)
async def get_event_media_stats(
    id_or_slug: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EventMediaStatsResponse:
    event: Event | None = None
    try:
        event_uuid = uuid.UUID(id_or_slug)
        result = await db.execute(select(Event).where(Event.id == event_uuid))
        event = result.scalar_one_or_none()
    except ValueError:
        pass

    if not event:
        result = await db.execute(select(Event).where(Event.slug == id_or_slug))
        event = result.scalar_one_or_none()

    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    # Restrict access: only host of the event or admin can view host dashboard stats
    if event.host_id != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view storage statistics for this event.",
        )

    media_res = await db.execute(
        select(
            Media.type,
            func.count(Media.id),
            func.coalesce(func.sum(Media.file_size_bytes), 0),
        )
        .where(Media.event_id == event.id, Media.status == "visible")
        .group_by(Media.type)
    )
    rows = media_res.all()

    photo_count = 0
    photo_size = 0
    video_count = 0
    video_size = 0

    for media_type, count, size_bytes in rows:
        m_type = (media_type or "").lower()
        if m_type in ("photo", "image"):
            photo_count += count
            photo_size += int(size_bytes or 0)
        elif m_type == "video":
            video_count += count
            video_size += int(size_bytes or 0)

    total_count = photo_count + video_count
    total_size = photo_size + video_size

    return EventMediaStatsResponse(
        event_id=event.id,
        photos=MediaCategoryStats(
            count=photo_count,
            total_size_bytes=photo_size,
            total_size_formatted=format_bytes(photo_size),
        ),
        videos=MediaCategoryStats(
            count=video_count,
            total_size_bytes=video_size,
            total_size_formatted=format_bytes(video_size),
        ),
        total=MediaCategoryStats(
            count=total_count,
            total_size_bytes=total_size,
            total_size_formatted=format_bytes(total_size),
        ),
        photo_count=photo_count,
        photo_size_bytes=photo_size,
        video_count=video_count,
        video_size_bytes=video_size,
        total_count=total_count,
        total_size_bytes=total_size,
    )



@router.patch("/{id}", response_model=EventResponse)
@router.put("/{id}", response_model=EventResponse)
async def update_event(
    id: uuid.UUID,
    event_in: EventUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EventResponse:
    result = await db.execute(select(Event).where(Event.id == id))
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    if event.host_id != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to update this event.",
        )

    if event_in.name is not None:
        event.name = event_in.name
    if event_in.type is not None:
        event.type = event_in.type
    if event_in.date is not None:
        event.date = event_in.date
    if event_in.city is not None:
        event.city = event_in.city
    if event_in.cover_photo_url is not None:
        event.cover_photo_url = event_in.cover_photo_url
    # status and plan control billing; only an admin may set them directly.
    # Hosts activate events by paying (POST /payments/verify).
    if event_in.status is not None or event_in.plan is not None:
        if current_user.role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an admin can change an event's status or plan.",
            )
        if event_in.status is not None:
            event.status = event_in.status
        if event_in.plan is not None:
            try:
                event.plan = get_plan(event_in.plan).code
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Unknown plan '{event_in.plan}'.",
                )
    if event_in.guest_pin is not None:
        event.guest_pin = event_in.guest_pin

    if event_in.enable_face_search is not None:
        event.face_search_enabled = event_in.enable_face_search
    elif event_in.face_search_enabled is not None:
        event.face_search_enabled = event_in.face_search_enabled

    if event_in.is_wedding is not None:
        event.is_wedding = event_in.is_wedding

    if event_in.slug is not None and event_in.slug != event.slug:
        slug_check = await db.execute(select(Event).where(Event.slug == event_in.slug))
        if slug_check.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An event with this slug already exists.",
            )
        event.slug = event_in.slug

    db.add(event)
    await db.commit()
    await db.refresh(event)

    p_count, v_count, g_count = await _get_event_counts(db, event.id)
    return _build_event_response(event, p_count, v_count, g_count, include_pin=True)


@router.get("/{event_id}/qr", response_model=EventQRResponse)
async def get_event_qr(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> EventQRResponse:
    result = await db.execute(select(Event).where(Event.id == event_id))
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    share_url = f"/e/{event.slug}"
    # Use standard QR code generator service or CDN asset
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=400x400&data={share_url}"
    encoded_text = f"Upload your photos to {event.name or 'our gallery'} at {share_url}"
    whatsapp_url = f"https://api.whatsapp.com/send?text={encoded_text}"

    return EventQRResponse(
        qr_url=qr_url,
        share_url=share_url,
        whatsapp_url=whatsapp_url,
    )


@router.post("/{event_id}/authenticate", response_model=EventPinAuthResponse)
async def authenticate_guest(
    event_id: uuid.UUID,
    payload: EventPinAuthRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> EventPinAuthResponse:
    result = await db.execute(select(Event).where(Event.id == event_id))
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    # Pre-check only: access is granted by registering (POST /{event_id}/guests).
    if not await check_event_pin(request, event, payload.pin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid PIN. Please try again.",
        )
    return EventPinAuthResponse(success=True, message="Authenticated successfully")


def _encode_cursor(media: Media) -> str:
    raw = f"{media.created_at.isoformat()}|{media.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        created_at, media_id = raw.split("|")
        return datetime.fromisoformat(created_at), uuid.UUID(media_id)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid cursor.",
        )


@router.get("/{id_or_slug}/gallery", response_model=GalleryResponse)
async def get_gallery(
    id_or_slug: str,
    album_id: uuid.UUID | None = Query(None, alias="albumId"),
    cursor: str | None = Query(None),
    search: str | None = Query(None, max_length=100),
    limit: int = Query(30, ge=1, le=100),
    viewer: Viewer = Depends(get_viewer),
    db: AsyncSession = Depends(get_db),
) -> GalleryResponse:
    event = await _resolve_event(db, id_or_slug)
    await authorize_event_viewer(db, event.id, event.host_id, viewer)

    filters = [Media.event_id == event.id, Media.status == "visible"]

    if album_id is not None:
        album = (
            await db.execute(
                select(Album).where(Album.event_id == event.id, Album.id == album_id)
            )
        ).scalar_one_or_none()
        if not album:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Album not found.",
            )
        try:
            filters.append(album_media_condition(album))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid face cluster UUID formats in dynamic filters.",
            )

    # Media has no text fields, so a search term matches album names.
    term = (search or "").strip()
    if term:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(
            Media.id.in_(
                select(AlbumMedia.media_id)
                .join(
                    Album,
                    and_(
                        Album.event_id == AlbumMedia.event_id,
                        Album.id == AlbumMedia.album_id,
                    ),
                )
                .where(
                    AlbumMedia.event_id == event.id,
                    Album.name.ilike(f"%{escaped}%", escape="\\"),
                )
            )
        )

    total_count = (
        await db.execute(select(func.count()).select_from(Media).where(*filters))
    ).scalar() or 0

    page_filters = list(filters)
    if cursor:
        cursor_time, cursor_id = _decode_cursor(cursor)
        page_filters.append(
            or_(
                Media.created_at < cursor_time,
                and_(Media.created_at == cursor_time, Media.id < cursor_id),
            )
        )

    res = await db.execute(
        select(Media)
        .where(*page_filters)
        .order_by(Media.created_at.desc(), Media.id.desc())
        .limit(limit + 1)
    )
    media_items = list(res.scalars().all())

    next_cursor = None
    if len(media_items) > limit:
        media_items = media_items[:limit]
        next_cursor = _encode_cursor(media_items[-1])

    album_ids_by_media: dict[uuid.UUID, list[uuid.UUID]] = {}
    if media_items:
        links = await db.execute(
            select(AlbumMedia.media_id, AlbumMedia.album_id).where(
                AlbumMedia.event_id == event.id,
                AlbumMedia.media_id.in_([m.id for m in media_items]),
            )
        )
        for media_id, linked_album_id in links.all():
            album_ids_by_media.setdefault(media_id, []).append(linked_album_id)

    albums_res = await db.execute(
        select(Album).where(Album.event_id == event.id).order_by(Album.created_at.desc())
    )
    albums = list(albums_res.scalars().all())

    return GalleryResponse(
        media=[
            media_to_response(m, album_ids_by_media.get(m.id, ())) for m in media_items
        ],
        albums=await _album_responses(db, event.id, albums),
        total_count=total_count,
        next_cursor=next_cursor,
    )


async def _album_responses(
    db: AsyncSession, event_id: uuid.UUID, albums: list[Album]
) -> list[AlbumResponse]:
    """Album cards with their visible-media counts (one grouped query for static albums)."""
    static_counts: dict[uuid.UUID, int] = {}
    if any(a.type != "dynamic" for a in albums):
        rows = await db.execute(
            select(AlbumMedia.album_id, func.count())
            .join(
                Media,
                and_(
                    Media.event_id == AlbumMedia.event_id,
                    Media.id == AlbumMedia.media_id,
                ),
            )
            .where(AlbumMedia.event_id == event_id, Media.status == "visible")
            .group_by(AlbumMedia.album_id)
        )
        static_counts = {album_id: count for album_id, count in rows.all()}

    responses = []
    for a in albums:
        if a.type == "dynamic":
            try:
                condition = album_media_condition(a)
            except ValueError:
                count = 0
            else:
                count = (
                    await db.execute(
                        select(func.count())
                        .select_from(Media)
                        .where(
                            Media.event_id == event_id,
                            Media.status == "visible",
                            condition,
                        )
                    )
                ).scalar() or 0
        else:
            count = static_counts.get(a.id, 0)
        responses.append(
            AlbumResponse(
                id=a.id,
                event_id=a.event_id,
                name=a.name,
                type=a.type or "static",
                emoji="📁",
                media_count=count,
                dynamic_filters=a.dynamic_filters,
                created_at=a.created_at,
            )
        )
    return responses

@router.post("/{id_or_slug}/face-search", response_model=FaceSearchResponse)
async def face_search(
    id_or_slug: str,
    image: UploadFile = File(...),
    viewer: Viewer = Depends(get_viewer),
    db: AsyncSession = Depends(get_db),
) -> FaceSearchResponse:
    event = await _resolve_event(db, id_or_slug)
    access = await authorize_event_viewer(db, event.id, event.host_id, viewer)

    if not event.face_search_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Face search is not enabled for this event.",
        )

    # Embedding extraction is CPU-heavy, so limit attempts before doing any work.
    attempts = await rate_limit.hit(
        f"face_search:{event.id}:{access.key}",
        settings.FACE_SEARCH_RATE_WINDOW_SECONDS,
    )
    if attempts is not None and attempts > settings.FACE_SEARCH_RATE_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many face searches. Please try again shortly.",
            headers={"Retry-After": str(settings.FACE_SEARCH_RATE_WINDOW_SECONDS)},
        )

    image_bytes = await image.read(FACE_SEARCH_MAX_IMAGE_BYTES + 1)
    if len(image_bytes) > FACE_SEARCH_MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Image is too large (max 10 MB).",
        )
    if not image_bytes:
        return FaceSearchResponse(media_ids=[])

    face_service = FaceEmbeddingService()
    embeddings = face_service.generate_embeddings(image_bytes)
    if not embeddings:
        return FaceSearchResponse(media_ids=[])

    # Only close matches, from visible media whose uploader's consent is still
    # active and whose embedding has not passed its purge date. No match means an
    # empty result: never fall back to returning arbitrary photos.
    distance = FaceEmbedding.embedding.cosine_distance(embeddings[0])
    result = await db.execute(
        select(FaceEmbedding.media_id)
        .join(FaceConsent, FaceConsent.id == FaceEmbedding.uploader_consent_id)
        .join(
            Media,
            and_(
                Media.event_id == FaceEmbedding.event_id,
                Media.id == FaceEmbedding.media_id,
            ),
        )
        .where(
            FaceEmbedding.event_id == event.id,
            Media.status == "visible",
            FaceConsent.consent_revoked_at.is_(None),
            FaceEmbedding.purge_at > datetime.now(timezone.utc),
            distance <= settings.FACE_MATCH_MAX_DISTANCE,
        )
        .order_by(distance)
        .limit(FACE_SEARCH_MAX_RESULTS * 4)
    )
    # A media item can hold several matching faces; keep the closest per item.
    matched_media_ids = list(dict.fromkeys(row[0] for row in result.all()))
    return FaceSearchResponse(media_ids=matched_media_ids[:FACE_SEARCH_MAX_RESULTS])
