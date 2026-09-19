import logging
import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from botocore.exceptions import ClientError

from src.api.deps import get_db, get_upload_identity, UploadIdentity
from src.models.media import Media
from src.models.user import User
from src.models.event import Event, GalleryCache
from src.models.face import FaceEmbedding, FaceCluster
from src.models.album import AlbumMedia
from src.schemas.media import MediaResponse, MediaConfirmRequest
from src.schemas.upload import UploadPresignRequest, UploadPresignResponse
from src.api.v1.uploads import generate_presigned_urls
from src.services.storage import R2StorageService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["media"])


@router.post("/presigned-urls", response_model=UploadPresignResponse)
async def media_presigned_urls(
    payload: UploadPresignRequest,
    identity: UploadIdentity = Depends(get_upload_identity),
    db: AsyncSession = Depends(get_db),
) -> UploadPresignResponse:
    return await generate_presigned_urls(payload, identity, db)


@router.post(
    "/confirm",
    response_model=MediaResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@router.post(
    "/confirm-upload",
    response_model=MediaResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def confirm_media_upload(
    payload: MediaConfirmRequest,
    identity: UploadIdentity = Depends(get_upload_identity),
    db: AsyncSession = Depends(get_db),
) -> MediaResponse:
    # 1. Authorize access to event
    if identity.user_id:
        event_res = await db.execute(select(Event).where(Event.id == payload.event_id))
        event = event_res.scalar_one_or_none()
        if not event:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Event not found.",
            )
        user_res = await db.execute(select(User).where(User.id == identity.user_id))
        user = user_res.scalar_one_or_none()
        if user and event.host_id != identity.user_id and user.role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to upload to this event.",
            )
    elif identity.guest_session_id:
        if payload.event_id != identity.event_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="X-Event-ID header does not match the event_id in payload.",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized identity.",
        )

    # 2. Idempotency Check: check if record already exists
    existing_res = await db.execute(
        select(Media).where(
            Media.event_id == payload.event_id,
            Media.idempotency_key == payload.idempotency_key,
        )
    )
    existing_media = existing_res.scalar_one_or_none()
    if existing_media:
        return MediaResponse(
            id=existing_media.id,
            event_id=existing_media.event_id,
            uploaded_by=existing_media.uploaded_by,
            guest_session_id=existing_media.guest_session_id,
            type=existing_media.type or "image",
            status=existing_media.status or "ready",
            url=f"https://cdn.yaadein.com/{existing_media.r2_object_key}" if existing_media.r2_object_key else None,
            thumbnail_url=existing_media.thumbnail_url or (f"https://cdn.yaadein.com/{existing_media.r2_object_key}" if existing_media.r2_object_key else None),
            r2_object_key=existing_media.r2_object_key,
            file_size_bytes=existing_media.file_size_bytes or 0,
            mime_type=existing_media.mime_type,
            width=existing_media.width,
            height=existing_media.height,
            duration_seconds=existing_media.duration_seconds,
            album_ids=[],
            created_at=existing_media.created_at,
        )

    # 3. Complete and verify upload in storage
    storage_service = R2StorageService()
    if payload.r2_upload_id:
        try:
            storage_service.complete_multipart_upload(
                payload.r2_object_key, payload.r2_upload_id
            )
        except ClientError:
            pass

    file_size_bytes = 0
    mime_type = "image/jpeg"
    checksum = ""

    try:
        head_data = storage_service.head_object(payload.r2_object_key)
        file_size_bytes = head_data.get("ContentLength", 0)
        mime_type = head_data.get("ContentType", "image/jpeg")
        checksum = head_data.get("ETag", "").strip('"')
    except Exception:
        pass

    _, ext = os.path.splitext(payload.r2_object_key)
    is_video = ext.lower() in (".mp4", ".mov", ".avi", ".mkv", ".webm")
    if payload.type:
        raw_type = payload.type.strip().lower()
        media_type = "video" if raw_type == "video" or is_video else "image"
    else:
        media_type = "video" if is_video else "image"

    # 5. Create Database record
    new_media = Media(
        event_id=payload.event_id,
        uploaded_by=identity.user_id,
        guest_session_id=identity.guest_session_id,
        type=media_type,
        r2_object_key=payload.r2_object_key,
        idempotency_key=payload.idempotency_key,
        status="visible",
        file_size_bytes=file_size_bytes,
        mime_type=mime_type,
        checksum=checksum,
    )
    db.add(new_media)
    await db.flush()

    # 6. Dispatch processing task
    if media_type == "video":
        try:
            from src.workers.tasks.media import process_video_upload

            process_video_upload.delay(str(payload.event_id), str(new_media.id))
        except Exception:
            pass
    elif media_type in ("image", "photo"):
        try:
            from src.workers.tasks.media import process_image_upload

            process_image_upload.delay(str(payload.event_id), str(new_media.id))
        except Exception:
            pass

    await db.commit()
    await db.refresh(new_media)

    return MediaResponse(
        id=new_media.id,
        event_id=new_media.event_id,
        uploaded_by=new_media.uploaded_by,
        guest_session_id=new_media.guest_session_id,
        type=new_media.type or "image",
        status=new_media.status or "ready",
        url=f"https://cdn.yaadein.com/{new_media.r2_object_key}",
        thumbnail_url=new_media.thumbnail_url or f"https://cdn.yaadein.com/{new_media.r2_object_key}",
        r2_object_key=new_media.r2_object_key,
        file_size_bytes=new_media.file_size_bytes or 0,
        mime_type=new_media.mime_type,
        width=new_media.width,
        height=new_media.height,
        duration_seconds=new_media.duration_seconds,
        album_ids=[],
        created_at=new_media.created_at,
    )


@router.delete("/{media_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_media(
    media_id: uuid.UUID,
    identity: UploadIdentity = Depends(get_upload_identity),
    db: AsyncSession = Depends(get_db),
) -> None:
    """
    DPDP Act 2023 (Section 12 - Right to Erasure) Compliant Media Deletion.
    Permanently erases:
      1. R2 object storage files (original, preview WebP, thumbnail WebP).
      2. Biometric vectors (face_embeddings).
      3. Album associations (album_media).
      4. Media row in database.
      5. Clears cover references (Event, FaceCluster) and invalidates GalleryCache.

    Authorization Matrix:
      - Event Host (event.host_id == identity.user_id)
      - Super Admin (user.role == "admin")
      - Authenticated Uploader (media.uploaded_by == identity.user_id)
      - Guest Uploader (media.guest_session_id == identity.guest_session_id and media.event_id == identity.event_id)
    """
    media_res = await db.execute(select(Media).where(Media.id == media_id))
    media = media_res.scalar_one_or_none()
    if not media:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media not found.",
        )

    # Fetch event
    event_res = await db.execute(select(Event).where(Event.id == media.event_id))
    event = event_res.scalar_one_or_none()

    # Authorization check under DPDP Right to Erasure policy
    authorized = False
    if identity.user_id:
        user_res = await db.execute(select(User).where(User.id == identity.user_id))
        user = user_res.scalar_one_or_none()
        if event and event.host_id == identity.user_id:
            authorized = True
        elif media.uploaded_by == identity.user_id:
            authorized = True
        elif user and user.role == "admin":
            authorized = True
    elif identity.guest_session_id:
        if (
            media.guest_session_id == identity.guest_session_id
            and media.event_id == identity.event_id
        ):
            authorized = True

    if not authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to delete this media under DPDP erasure policy.",
        )

    # 1. Purge R2 Storage Objects (original, preview, thumbnail)
    storage_service = R2StorageService()
    r2_keys_to_purge = [
        media.r2_object_key,
        f"events/{media.event_id}/previews/{media.id}.webp",
        f"events/{media.event_id}/thumbnails/{media.id}.webp",
    ]
    storage_service.delete_objects([k for k in r2_keys_to_purge if k])

    # 2. Database Purge: Face Embeddings and Album Associations
    await db.execute(
        delete(FaceEmbedding).where(
            FaceEmbedding.event_id == media.event_id,
            FaceEmbedding.media_id == media.id,
        )
    )
    await db.execute(
        delete(AlbumMedia).where(
            AlbumMedia.event_id == media.event_id,
            AlbumMedia.media_id == media.id,
        )
    )

    # 3. Disassociate Cover Photo / Face Cluster References
    if event and event.cover_photo_url and (str(media.id) in event.cover_photo_url or event.cover_photo_url == media.thumbnail_url):
        event.cover_photo_url = None

    if media.thumbnail_url:
        await db.execute(
            update(FaceCluster)
            .where(
                FaceCluster.event_id == media.event_id,
                FaceCluster.cover_thumbnail_url == media.thumbnail_url,
            )
            .values(cover_thumbnail_url=None)
        )

    # 4. Invalidate Gallery Cache
    await db.execute(
        delete(GalleryCache).where(GalleryCache.event_id == media.event_id)
    )

    # 5. Delete Media record from DB
    await db.delete(media)
    await db.commit()

    # 6. Audit Logging for DPDP Compliance
    logger.info(
        "DPDP_ERASURE_COMPLETED: media_id=%s, event_id=%s, actor_user_id=%s, actor_guest_session_id=%s, purged_r2_keys=%s",
        media.id,
        media.event_id,
        identity.user_id,
        identity.guest_session_id,
        r2_keys_to_purge,
    )
