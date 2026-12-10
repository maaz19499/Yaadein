import uuid
from collections.abc import Iterable

from src.config import settings
from src.models.media import Media
from src.schemas.media import MediaResponse


def public_url(object_key: str) -> str:
    base = (
        settings.MEDIA_BASE_URL
        or f"{settings.R2_ENDPOINT_URL}/{settings.R2_BUCKET_NAME}"
    )
    return f"{base.rstrip('/')}/{object_key}"


def media_to_response(
    media: Media, album_ids: Iterable[uuid.UUID] = ()
) -> MediaResponse:
    """Build the API representation of a media row.

    Once the worker has processed an item (`thumbnail_url` is set) the grid uses the
    WebP thumbnail and photos use the 1600px WebP preview; videos keep their original
    file. Items that are not processed yet expose no URLs, except visible legacy rows,
    which fall back to the original so they keep rendering.
    """
    original = public_url(media.r2_object_key) if media.r2_object_key else None
    url: str | None = None
    thumbnail_url: str | None = None

    if media.thumbnail_url:
        thumbnail_url = public_url(f"events/{media.event_id}/thumbnails/{media.id}.webp")
        url = (
            original
            if media.type == "video"
            else public_url(f"events/{media.event_id}/previews/{media.id}.webp")
        )
    elif media.status == "visible":
        url = thumbnail_url = original

    return MediaResponse(
        id=media.id,
        event_id=media.event_id,
        uploaded_by=media.uploaded_by,
        guest_session_id=media.guest_session_id,
        type=media.type or "image",
        status=media.status or "ready",
        url=url,
        thumbnail_url=thumbnail_url,
        r2_object_key=media.r2_object_key,
        file_size_bytes=media.file_size_bytes or 0,
        mime_type=media.mime_type,
        width=media.width,
        height=media.height,
        duration_seconds=media.duration_seconds,
        album_ids=[str(a) for a in album_ids],
        created_at=media.created_at,
    )
