import uuid

from sqlalchemy import ColumnElement, false, select

from src.models.album import Album, AlbumMedia
from src.models.face import FaceEmbedding
from src.models.media import Media


def album_media_condition(album: Album) -> ColumnElement[bool]:
    """SQL condition selecting the media that belong to `album`.

    Raises ValueError if a dynamic album holds malformed face cluster ids.
    """
    if album.type == "dynamic":
        cluster_ids = [
            uuid.UUID(cid) if isinstance(cid, str) else cid
            for cid in (album.dynamic_filters or {}).get("face_cluster_ids", [])
        ]
        if not cluster_ids:
            return false()
        return Media.id.in_(
            select(FaceEmbedding.media_id).where(
                FaceEmbedding.event_id == album.event_id,
                FaceEmbedding.cluster_id.in_(cluster_ids),
            )
        )

    return Media.id.in_(
        select(AlbumMedia.media_id).where(
            AlbumMedia.event_id == album.event_id,
            AlbumMedia.album_id == album.id,
        )
    )
