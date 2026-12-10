import hashlib
from datetime import datetime, timezone
import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import (
    get_db,
    get_upload_identity,
    UploadIdentity,
    authorize_identity_for_event,
)
from src.models.event import Event
from src.schemas.upload import (
    UploadPresignRequest,
    UploadPresignResponse,
    PresignFileResponse,
    PresignedChunk,
)
from src.services.storage import UPLOAD_CHUNK_SIZE_BYTES, R2StorageService

router = APIRouter(tags=["uploads"])


async def authorize_event_upload(
    db: AsyncSession, identity: UploadIdentity, event_id: uuid.UUID
) -> Event:
    """Allow the event's host, an admin, or a registered guest to upload.

    Uploads are only accepted while the event is active and its upload window is
    open (409 otherwise), so unpaid events cannot be used for storage.
    """
    event = (
        await db.execute(select(Event).where(Event.id == event_id))
    ).scalar_one_or_none()
    if not event:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Event not found.",
        )

    await authorize_identity_for_event(
        db, identity, event_id, event.host_id, "Not authorized to upload to this event."
    )

    if event.status != "active":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This event is not active. Uploads are available once it is activated.",
        )
    if event.upload_expires_at and event.upload_expires_at <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The upload window for this event has closed.",
        )
    return event


@router.post("/presign", response_model=UploadPresignResponse)
@router.post("/presigned-urls", response_model=UploadPresignResponse)
async def generate_presigned_urls(
    payload: UploadPresignRequest,
    identity: UploadIdentity = Depends(get_upload_identity),
    db: AsyncSession = Depends(get_db),
) -> UploadPresignResponse:
    await authorize_event_upload(db, identity, payload.event_id)

    storage_service = R2StorageService()
    files_response = []

    for file in payload.files:
        file_name = file.filename or file.file_name or "upload.jpg"
        file_size = file.size_bytes or file.file_size_bytes or (5 * 1024 * 1024)
        client_id = file.client_file_id or f"file_{uuid.uuid4().hex[:10]}"

        _, ext = os.path.splitext(file_name)
        if not ext:
            ext = ".jpg"
        object_key = f"events/{payload.event_id}/originals/{client_id}{ext}"

        # Calculate unique idempotency key
        unique_str = f"{payload.event_id}-{client_id}-{identity.guest_session_id or identity.user_id}"
        idempotency_key = f"idem-{hashlib.md5(unique_str.encode()).hexdigest()}"

        chunk_size_limit = UPLOAD_CHUNK_SIZE_BYTES

        if file_size > chunk_size_limit:
            # Multipart upload presigning
            upload_id, part_urls = (
                storage_service.generate_presigned_multipart_upload_urls(
                    object_key=object_key,
                    file_size=file_size,
                )
            )
            chunks = [
                PresignedChunk(part_number=p["part_number"], url=p["url"])
                for p in part_urls
            ]
            part_url_strings = [p["url"] for p in part_urls]

            file_resp = PresignFileResponse(
                client_file_id=client_id,
                file_id=client_id,
                r2_upload_id=upload_id,
                upload_id=upload_id,
                r2_object_key=object_key,
                idempotency_key=idempotency_key,
                chunk_size_bytes=chunk_size_limit,
                chunk_size=chunk_size_limit,
                confirm_url="/api/v1/media/confirm-upload",
                part_urls=part_url_strings,
                chunks=chunks,
            )
            files_response.append(file_resp)
        else:
            # Single-part upload presigning
            url = storage_service.generate_presigned_upload_url(object_key)
            chunks = [PresignedChunk(part_number=1, url=url)]

            file_resp = PresignFileResponse(
                client_file_id=client_id,
                file_id=client_id,
                r2_upload_id=None,
                upload_id=None,
                r2_object_key=object_key,
                idempotency_key=idempotency_key,
                chunk_size_bytes=None,
                chunk_size=None,
                confirm_url="/api/v1/media/confirm-upload",
                part_urls=[url],
                chunks=chunks,
            )
            files_response.append(file_resp)

    return UploadPresignResponse(files=files_response, uploads=files_response)
