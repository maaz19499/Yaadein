"""Guest PIN, gallery/download access control and face-search tests."""

from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock
import uuid

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from botocore.exceptions import ClientError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models.album import Album, AlbumMedia
from src.models.event import Event
from src.models.face import FaceConsent, FaceEmbedding
from src.models.media import Media
from tests.api.test_events import create_test_user, delete_test_user

PIN = "4821"
QUERY_VECTOR = [1.0] + [0.0] * 127


def _vector_at_distance(distance: float) -> list[float]:
    """A unit vector whose cosine distance from QUERY_VECTOR is `distance`."""
    cos = 1.0 - distance
    return [cos, (1.0 - cos * cos) ** 0.5] + [0.0] * 126


class Scenario:
    def __init__(
        self,
        client: TestClient,
        db: AsyncSession,
        host_id: uuid.UUID,
        host_headers: dict[str, str],
        other_headers: dict[str, str],
        event_id: uuid.UUID,
        slug: str,
    ) -> None:
        self.client = client
        self.db = db
        self.host_id = host_id
        self.host_headers = host_headers
        self.other_headers = other_headers
        self.event_id = event_id
        self.slug = slug

    def register(
        self,
        pin: str | None = PIN,
        session_id: uuid.UUID | None = None,
        consent: bool = True,
        event_id: uuid.UUID | None = None,
    ) -> Any:
        body: dict[str, Any] = {
            "guestSessionId": str(session_id or uuid.uuid4()),
            "name": "Guest",
            "faceSearchConsent": consent,
        }
        if pin is not None:
            body["pin"] = pin
        return self.client.post(
            f"/api/v1/events/{event_id or self.event_id}/guests", json=body
        )

    def join(self, consent: bool = True) -> tuple[uuid.UUID, dict[str, str]]:
        session_id = uuid.uuid4()
        res = self.register(session_id=session_id, consent=consent)
        assert res.status_code == status.HTTP_200_OK, res.text
        return session_id, self.guest_headers(session_id)

    def guest_headers(
        self, session_id: uuid.UUID, event_id: uuid.UUID | None = None
    ) -> dict[str, str]:
        return {
            "X-Guest-Session-ID": str(session_id),
            "X-Event-ID": str(event_id or self.event_id),
        }

    def gallery(self, headers: dict[str, str] | None = None) -> Any:
        return self.client.get(
            f"/api/v1/events/{self.slug}/gallery", headers=headers or {}
        )

    def face_search(self, headers: dict[str, str] | None = None) -> Any:
        return self.client.post(
            f"/api/v1/events/{self.slug}/face-search",
            files={"image": ("selfie.jpg", b"fake-image", "image/jpeg")},
            headers=headers or {},
        )

    async def add_media(
        self, status_: str = "visible", uploaded_by: uuid.UUID | None = None
    ) -> uuid.UUID:
        media = Media(
            event_id=self.event_id,
            uploaded_by=uploaded_by or self.host_id,
            type="image",
            r2_object_key=f"events/{self.event_id}/{uuid.uuid4().hex}.jpg",
            idempotency_key=uuid.uuid4().hex,
            status=status_,
            file_size_bytes=1000,
        )
        self.db.add(media)
        await self.db.commit()
        return media.id

    async def add_embedding(
        self,
        media_id: uuid.UUID,
        session_id: uuid.UUID,
        vector: list[float],
        purge_in_days: int = 30,
    ) -> None:
        consent = (
            await self.db.execute(
                select(FaceConsent).where(
                    FaceConsent.event_id == self.event_id,
                    FaceConsent.guest_session_id == session_id,
                )
            )
        ).scalar_one()
        self.db.add(
            FaceEmbedding(
                event_id=self.event_id,
                media_id=media_id,
                embedding=vector,
                uploader_consent_id=consent.id,
                purge_at=datetime.now(timezone.utc) + timedelta(days=purge_in_days),
            )
        )
        await self.db.commit()

    async def revoke_consent(self, session_id: uuid.UUID) -> None:
        consent = (
            await self.db.execute(
                select(FaceConsent).where(
                    FaceConsent.event_id == self.event_id,
                    FaceConsent.guest_session_id == session_id,
                )
            )
        ).scalar_one()
        consent.consent_revoked_at = datetime.now(timezone.utc)
        await self.db.commit()


@pytest.fixture(autouse=True)
def fake_face_service(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    service = MagicMock()
    service.generate_embeddings.return_value = [QUERY_VECTOR]
    monkeypatch.setattr(
        "src.api.v1.events.FaceEmbeddingService", MagicMock(return_value=service)
    )
    return service


@pytest.fixture
async def scenario(
    client: TestClient, db_session: AsyncSession
) -> AsyncGenerator[Scenario, None]:
    host_id, host_headers = await create_test_user(db_session, "Host Meera", "host")
    other_id, other_headers = await create_test_user(db_session, "Other Host", "host")

    res = client.post(
        "/api/v1/events",
        json={
            "name": "Meera Wedding",
            "plan": "starter",
            "guestPin": PIN,
            "enableFaceSearch": True,
        },
        headers=host_headers,
    )
    assert res.status_code == status.HTTP_201_CREATED, res.text
    data = res.json()
    event_id = uuid.UUID(data["id"])

    try:
        yield Scenario(
            client,
            db_session,
            host_id,
            host_headers,
            other_headers,
            event_id,
            data["slug"],
        )
    finally:
        await db_session.rollback()
        event = (
            await db_session.execute(select(Event).where(Event.id == event_id))
        ).scalar_one_or_none()
        if event:
            await db_session.delete(event)
            await db_session.commit()
        await delete_test_user(db_session, host_id)
        await delete_test_user(db_session, other_id)


# ---------------------------------------------------------------- PIN


@pytest.mark.asyncio
async def test_register_requires_pin(scenario: Scenario) -> None:
    assert scenario.register(pin=None).status_code == status.HTTP_403_FORBIDDEN
    assert scenario.register(pin="0000").status_code == status.HTTP_403_FORBIDDEN
    assert scenario.register(pin=PIN).status_code == status.HTTP_200_OK


@pytest.mark.asyncio
async def test_wrong_pin_does_not_create_guest(scenario: Scenario) -> None:
    session_id = uuid.uuid4()
    assert (
        scenario.register(pin="0000", session_id=session_id).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        scenario.gallery(scenario.guest_headers(session_id)).status_code
        == status.HTTP_403_FORBIDDEN
    )


@pytest.mark.asyncio
async def test_register_without_pin_on_open_event(
    client: TestClient, scenario: Scenario
) -> None:
    res = client.post(
        "/api/v1/events",
        json={"name": "Open Party", "plan": "starter"},
        headers=scenario.host_headers,
    )
    open_event_id = uuid.UUID(res.json()["id"])
    try:
        assert res.json()["hasPin"] is False
        assert (
            scenario.register(pin=None, event_id=open_event_id).status_code
            == status.HTTP_200_OK
        )
    finally:
        event = (
            await scenario.db.execute(select(Event).where(Event.id == open_event_id))
        ).scalar_one()
        await scenario.db.delete(event)
        await scenario.db.commit()


@pytest.mark.asyncio
async def test_pin_attempts_are_throttled(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "GUEST_PIN_MAX_ATTEMPTS", 3)
    for _ in range(3):
        assert scenario.register(pin="0000").status_code == status.HTTP_403_FORBIDDEN
    blocked = scenario.register(pin="0000")
    assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "Retry-After" in blocked.headers
    # Even the right PIN is refused while throttled.
    assert scenario.register(pin=PIN).status_code == status.HTTP_429_TOO_MANY_REQUESTS


@pytest.mark.asyncio
async def test_correct_pin_resets_throttle(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "GUEST_PIN_MAX_ATTEMPTS", 3)
    for _ in range(2):
        scenario.register(pin="0000")
    assert scenario.register(pin=PIN).status_code == status.HTTP_200_OK
    for _ in range(3):
        assert scenario.register(pin="0000").status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_authenticate_endpoint_enforces_pin(scenario: Scenario) -> None:
    url = f"/api/v1/events/{scenario.event_id}/authenticate"
    wrong = scenario.client.post(url, json={"pin": "0000"})
    assert wrong.status_code == status.HTTP_403_FORBIDDEN
    right = scenario.client.post(url, json={"pin": PIN})
    assert right.status_code == status.HTTP_200_OK
    assert right.json()["success"] is True


@pytest.mark.asyncio
async def test_authenticate_endpoint_is_throttled(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "GUEST_PIN_MAX_ATTEMPTS", 2)
    url = f"/api/v1/events/{scenario.event_id}/authenticate"
    for _ in range(2):
        assert (
            scenario.client.post(url, json={"pin": "0000"}).status_code
            == status.HTTP_403_FORBIDDEN
        )
    assert (
        scenario.client.post(url, json={"pin": "0000"}).status_code
        == status.HTTP_429_TOO_MANY_REQUESTS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_pin", ["12", "12345", "abcd", "12 4"])
async def test_event_pin_must_be_four_digits(
    scenario: Scenario, bad_pin: str
) -> None:
    res = scenario.client.post(
        "/api/v1/events",
        json={"name": "Bad PIN", "plan": "starter", "guestPin": bad_pin},
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ---------------------------------------------------------------- PIN visibility


@pytest.mark.asyncio
async def test_pin_visible_only_to_host_or_admin(scenario: Scenario) -> None:
    url = f"/api/v1/events/{scenario.event_id}"

    as_host = scenario.client.get(url, headers=scenario.host_headers).json()
    assert as_host["guestPin"] == PIN
    assert as_host["hasPin"] is True

    for headers in ({}, scenario.other_headers):
        body = scenario.client.get(url, headers=headers).json()
        assert body["guestPin"] is None
        assert body["hasPin"] is True

    by_slug = scenario.client.get(f"/api/v1/events/slug/{scenario.slug}").json()
    assert "guestPin" not in by_slug
    assert by_slug["hasPin"] is True


# ---------------------------------------------------------------- gallery access


@pytest.mark.asyncio
async def test_gallery_requires_authentication(scenario: Scenario) -> None:
    assert scenario.gallery().status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_gallery_rejects_unregistered_guest(scenario: Scenario) -> None:
    res = scenario.gallery(scenario.guest_headers(uuid.uuid4()))
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_gallery_rejects_non_host_user(scenario: Scenario) -> None:
    assert (
        scenario.gallery(scenario.other_headers).status_code
        == status.HTTP_403_FORBIDDEN
    )


@pytest.mark.asyncio
async def test_gallery_rejects_guest_of_another_event(
    client: TestClient, scenario: Scenario
) -> None:
    res = client.post(
        "/api/v1/events",
        json={"name": "Second Event", "plan": "starter"},
        headers=scenario.host_headers,
    )
    second_id = uuid.UUID(res.json()["id"])
    try:
        session_id = uuid.uuid4()
        assert (
            scenario.register(pin=None, session_id=session_id, event_id=second_id)
            .status_code
            == status.HTTP_200_OK
        )
        # Registered for the second event, presented against the first.
        headers = scenario.guest_headers(session_id, event_id=scenario.event_id)
        assert scenario.gallery(headers).status_code == status.HTTP_403_FORBIDDEN
        # Claiming the second event while asking for the first is also refused.
        headers = scenario.guest_headers(session_id, event_id=second_id)
        assert scenario.gallery(headers).status_code == status.HTTP_403_FORBIDDEN
    finally:
        event = (
            await scenario.db.execute(select(Event).where(Event.id == second_id))
        ).scalar_one()
        await scenario.db.delete(event)
        await scenario.db.commit()


@pytest.mark.asyncio
async def test_gallery_allows_registered_guest_and_host(scenario: Scenario) -> None:
    media_id = await scenario.add_media()
    _, guest_headers = scenario.join()

    for headers in (guest_headers, scenario.host_headers):
        res = scenario.gallery(headers)
        assert res.status_code == status.HTTP_200_OK
        assert [m["id"] for m in res.json()["media"]] == [str(media_id)]


@pytest.mark.asyncio
async def test_gallery_hides_non_visible_media(scenario: Scenario) -> None:
    visible = await scenario.add_media("visible")
    await scenario.add_media("rejected")
    await scenario.add_media("processing")
    res = scenario.gallery(scenario.host_headers)
    assert [m["id"] for m in res.json()["media"]] == [str(visible)]


@pytest.mark.asyncio
async def test_gallery_rejects_malformed_guest_headers(scenario: Scenario) -> None:
    res = scenario.gallery(
        {"X-Guest-Session-ID": "not-a-uuid", "X-Event-ID": str(scenario.event_id)}
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


# ---------------------------------------------------------------- albums / downloads access


@pytest.mark.asyncio
async def test_albums_list_access(scenario: Scenario) -> None:
    url = f"/api/v1/events/{scenario.event_id}/albums"
    _, guest_headers = scenario.join()

    assert scenario.client.get(url).status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        scenario.client.get(url, headers=scenario.other_headers).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        scenario.client.get(url, headers=scenario.guest_headers(uuid.uuid4())).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert scenario.client.get(url, headers=guest_headers).status_code == status.HTTP_200_OK
    assert (
        scenario.client.get(url, headers=scenario.host_headers).status_code
        == status.HTTP_200_OK
    )


@pytest.mark.asyncio
async def test_download_requires_host_or_registered_guest(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_id = await scenario.add_media()
    url = f"/api/v1/media/{scenario.event_id}/{media_id}/download"
    storage = MagicMock()
    storage.generate_presigned_download_url.return_value = "https://files.test/x"
    monkeypatch.setattr(
        "src.api.v1.downloads.R2StorageService", MagicMock(return_value=storage)
    )
    _, guest_headers = scenario.join()

    def get(headers: dict[str, str]) -> Any:
        return scenario.client.get(url, headers=headers, follow_redirects=False)

    assert get(scenario.other_headers).status_code == status.HTTP_403_FORBIDDEN
    assert (
        get(scenario.guest_headers(uuid.uuid4())).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert get(guest_headers).status_code == status.HTTP_307_TEMPORARY_REDIRECT
    assert get(scenario.host_headers).status_code == status.HTTP_307_TEMPORARY_REDIRECT


# ---------------------------------------------------------------- face search


@pytest.mark.asyncio
async def test_face_search_requires_viewer(scenario: Scenario) -> None:
    assert scenario.face_search().status_code == status.HTTP_401_UNAUTHORIZED
    assert (
        scenario.face_search(scenario.guest_headers(uuid.uuid4())).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        scenario.face_search(scenario.other_headers).status_code
        == status.HTTP_403_FORBIDDEN
    )


@pytest.mark.asyncio
async def test_face_search_disabled_event(scenario: Scenario) -> None:
    event = (
        await scenario.db.execute(select(Event).where(Event.id == scenario.event_id))
    ).scalar_one()
    event.face_search_enabled = False
    await scenario.db.commit()

    res = scenario.face_search(scenario.host_headers)
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_face_search_returns_only_matching_media(scenario: Scenario) -> None:
    session_id, headers = scenario.join()
    match = await scenario.add_media()
    other = await scenario.add_media()
    await scenario.add_embedding(match, session_id, QUERY_VECTOR)
    await scenario.add_embedding(other, session_id, _vector_at_distance(1.0))

    res = scenario.face_search(headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["mediaIds"] == [str(match)]


@pytest.mark.asyncio
async def test_face_search_no_match_is_empty(scenario: Scenario) -> None:
    """No close match must not fall back to returning arbitrary photos."""
    session_id, headers = scenario.join()
    media = await scenario.add_media()
    await scenario.add_embedding(media, session_id, _vector_at_distance(1.0))

    res = scenario.face_search(headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["mediaIds"] == []


@pytest.mark.asyncio
async def test_face_search_respects_distance_threshold(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FACE_MATCH_MAX_DISTANCE", 0.6)
    session_id, headers = scenario.join()
    near = await scenario.add_media()
    far = await scenario.add_media()
    await scenario.add_embedding(near, session_id, _vector_at_distance(0.5))
    await scenario.add_embedding(far, session_id, _vector_at_distance(0.7))

    res = scenario.face_search(headers)
    assert res.json()["mediaIds"] == [str(near)]


@pytest.mark.asyncio
async def test_face_search_orders_by_closeness(scenario: Scenario) -> None:
    session_id, headers = scenario.join()
    farther = await scenario.add_media()
    closer = await scenario.add_media()
    await scenario.add_embedding(farther, session_id, _vector_at_distance(0.4))
    await scenario.add_embedding(closer, session_id, _vector_at_distance(0.1))

    res = scenario.face_search(headers)
    assert res.json()["mediaIds"] == [str(closer), str(farther)]


@pytest.mark.asyncio
async def test_face_search_excludes_revoked_consent(scenario: Scenario) -> None:
    session_id, headers = scenario.join()
    media = await scenario.add_media()
    await scenario.add_embedding(media, session_id, QUERY_VECTOR)
    await scenario.revoke_consent(session_id)

    assert scenario.face_search(headers).json()["mediaIds"] == []


@pytest.mark.asyncio
async def test_face_search_excludes_purged_embeddings(scenario: Scenario) -> None:
    session_id, headers = scenario.join()
    media = await scenario.add_media()
    await scenario.add_embedding(media, session_id, QUERY_VECTOR, purge_in_days=-1)

    assert scenario.face_search(headers).json()["mediaIds"] == []


@pytest.mark.asyncio
async def test_face_search_excludes_non_visible_media(scenario: Scenario) -> None:
    session_id, headers = scenario.join()
    rejected = await scenario.add_media("rejected")
    await scenario.add_embedding(rejected, session_id, QUERY_VECTOR)

    assert scenario.face_search(headers).json()["mediaIds"] == []


@pytest.mark.asyncio
async def test_face_search_is_scoped_to_event(
    client: TestClient, scenario: Scenario
) -> None:
    session_id, headers = scenario.join()
    res = client.post(
        "/api/v1/events",
        json={"name": "Other Event", "plan": "starter", "enableFaceSearch": True},
        headers=scenario.host_headers,
    )
    other_event_id = uuid.UUID(res.json()["id"])
    try:
        other_session = uuid.uuid4()
        scenario.register(pin=None, session_id=other_session, event_id=other_event_id)
        consent = (
            await scenario.db.execute(
                select(FaceConsent).where(FaceConsent.event_id == other_event_id)
            )
        ).scalar_one()
        media = Media(
            event_id=other_event_id,
            uploaded_by=scenario.host_id,
            type="image",
            r2_object_key=f"events/{other_event_id}/x.jpg",
            idempotency_key=uuid.uuid4().hex,
            status="visible",
        )
        scenario.db.add(media)
        await scenario.db.commit()
        scenario.db.add(
            FaceEmbedding(
                event_id=other_event_id,
                media_id=media.id,
                embedding=QUERY_VECTOR,
                uploader_consent_id=consent.id,
                purge_at=datetime.now(timezone.utc) + timedelta(days=30),
            )
        )
        await scenario.db.commit()

        assert scenario.face_search(headers).json()["mediaIds"] == []
    finally:
        event = (
            await scenario.db.execute(select(Event).where(Event.id == other_event_id))
        ).scalar_one()
        await scenario.db.delete(event)
        await scenario.db.commit()


@pytest.mark.asyncio
async def test_face_search_no_face_in_image(
    scenario: Scenario, fake_face_service: MagicMock
) -> None:
    fake_face_service.generate_embeddings.return_value = []
    res = scenario.face_search(scenario.host_headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["mediaIds"] == []


@pytest.mark.asyncio
async def test_face_search_is_rate_limited(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "FACE_SEARCH_RATE_LIMIT", 2)
    for _ in range(2):
        assert (
            scenario.face_search(scenario.host_headers).status_code
            == status.HTTP_200_OK
        )
    assert (
        scenario.face_search(scenario.host_headers).status_code
        == status.HTTP_429_TOO_MANY_REQUESTS
    )


@pytest.mark.asyncio
async def test_face_search_rejects_oversized_image(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.api.v1.events.FACE_SEARCH_MAX_IMAGE_BYTES", 5)
    res = scenario.face_search(scenario.host_headers)
    assert res.status_code == status.HTTP_413_CONTENT_TOO_LARGE


# ---------------------------------------------------------------- gallery (B3)


def _ts(seconds: int) -> datetime:
    return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)


async def _insert_media(
    s: Scenario,
    created_at: datetime,
    media_type: str = "image",
    thumbnail_url: str | None = None,
    status_: str = "visible",
) -> uuid.UUID:
    media = Media(
        event_id=s.event_id,
        uploaded_by=s.host_id,
        type=media_type,
        r2_object_key=f"events/{s.event_id}/originals/{uuid.uuid4().hex}.jpg",
        idempotency_key=uuid.uuid4().hex,
        status=status_,
        thumbnail_url=thumbnail_url,
        created_at=created_at,
    )
    s.db.add(media)
    await s.db.commit()
    return media.id


async def _insert_album(
    s: Scenario, name: str, media_ids: list[uuid.UUID]
) -> uuid.UUID:
    album = Album(event_id=s.event_id, name=name, type="static")
    s.db.add(album)
    await s.db.commit()
    for media_id in media_ids:
        s.db.add(AlbumMedia(event_id=s.event_id, album_id=album.id, media_id=media_id))
    await s.db.commit()
    return album.id


def _ids(res: Any) -> list[str]:
    return [m["id"] for m in res.json()["media"]]


@pytest.mark.asyncio
async def test_gallery_cursor_pages_without_gaps_or_duplicates(
    scenario: Scenario,
) -> None:
    # Five rows share one timestamp: a created_at-only cursor would skip or repeat them.
    same = [await _insert_media(s=scenario, created_at=_ts(10)) for _ in range(5)]
    newest = await _insert_media(scenario, _ts(20))
    oldest = await _insert_media(scenario, _ts(1))

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        url = f"/api/v1/events/{scenario.slug}/gallery?limit=2"
        if cursor:
            url += f"&cursor={cursor}"
        body = scenario.client.get(url, headers=scenario.host_headers).json()
        seen += [m["id"] for m in body["media"]]
        assert body["totalCount"] == 7
        cursor = body["nextCursor"]
        if not cursor:
            break

    assert len(seen) == 7 and len(set(seen)) == 7
    assert set(seen) == {str(i) for i in [*same, newest, oldest]}
    assert seen[0] == str(newest) and seen[-1] == str(oldest)


@pytest.mark.asyncio
async def test_gallery_rejects_invalid_cursor(scenario: Scenario) -> None:
    res = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery?cursor=not-a-cursor",
        headers=scenario.host_headers,
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.asyncio
async def test_gallery_filters_by_album(scenario: Scenario) -> None:
    a = await _insert_media(scenario, _ts(1))
    b = await _insert_media(scenario, _ts(2))
    await _insert_media(scenario, _ts(3))
    album_id = await _insert_album(scenario, "Sangeet", [a, b])

    res = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery?albumId={album_id}",
        headers=scenario.host_headers,
    )
    assert _ids(res) == [str(b), str(a)]
    assert res.json()["totalCount"] == 2

    missing = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery?albumId={uuid.uuid4()}",
        headers=scenario.host_headers,
    )
    assert missing.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_gallery_search_matches_album_names(scenario: Scenario) -> None:
    mehendi = await _insert_media(scenario, _ts(1))
    await _insert_media(scenario, _ts(2))
    await _insert_album(scenario, "Mehendi Night", [mehendi])

    def search(term: str) -> Any:
        return scenario.client.get(
            f"/api/v1/events/{scenario.slug}/gallery",
            params={"search": term},
            headers=scenario.host_headers,
        )

    assert _ids(search("mehen")) == [str(mehendi)]
    assert _ids(search("nothing")) == []
    # LIKE wildcards in user input are literal.
    assert _ids(search("%")) == []


@pytest.mark.asyncio
async def test_gallery_reports_album_ids_and_media_counts(scenario: Scenario) -> None:
    a = await _insert_media(scenario, _ts(1))
    b = await _insert_media(scenario, _ts(2))
    hidden = await _insert_media(scenario, _ts(3), status_="rejected")
    album_id = await _insert_album(scenario, "Stage", [a, b, hidden])

    body = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery", headers=scenario.host_headers
    ).json()

    by_id = {m["id"]: m for m in body["media"]}
    assert by_id[str(a)]["albumIds"] == [str(album_id)]
    assert by_id[str(b)]["albumIds"] == [str(album_id)]
    (album,) = body["albums"]
    assert album["name"] == "Stage"
    assert album["mediaCount"] == 2  # the rejected item is not counted


@pytest.mark.asyncio
async def test_gallery_urls_use_processed_variants(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "MEDIA_BASE_URL", "https://cdn.test/")
    photo = await _insert_media(scenario, _ts(1), thumbnail_url="x")
    video = await _insert_media(scenario, _ts(2), "video", thumbnail_url="x")
    legacy = await _insert_media(scenario, _ts(3))

    body = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery", headers=scenario.host_headers
    ).json()
    by_id = {m["id"]: m for m in body["media"]}
    base = f"https://cdn.test/events/{scenario.event_id}"

    assert by_id[str(photo)]["thumbnailUrl"] == f"{base}/thumbnails/{photo}.webp"
    assert by_id[str(photo)]["url"] == f"{base}/previews/{photo}.webp"
    assert by_id[str(video)]["thumbnailUrl"] == f"{base}/thumbnails/{video}.webp"
    assert by_id[str(video)]["url"].startswith(f"{base}/originals/")
    # No processed variants yet: falls back to the original for both.
    assert by_id[str(legacy)]["url"] == by_id[str(legacy)]["thumbnailUrl"]
    assert by_id[str(legacy)]["url"].startswith(f"{base}/originals/")


@pytest.mark.asyncio
async def test_media_urls_default_to_storage_endpoint(scenario: Scenario) -> None:
    await _insert_media(scenario, _ts(1))
    body = scenario.client.get(
        f"/api/v1/events/{scenario.slug}/gallery", headers=scenario.host_headers
    ).json()
    assert "cdn.yaadein.com" not in body["media"][0]["url"]
    assert body["media"][0]["url"].startswith(
        f"{settings.R2_ENDPOINT_URL}/{settings.R2_BUCKET_NAME}/"
    )


@pytest.mark.asyncio
async def test_list_events_returns_per_event_counts(
    client: TestClient, scenario: Scenario
) -> None:
    await _insert_media(scenario, _ts(1))
    await _insert_media(scenario, _ts(2), "video")
    await _insert_media(scenario, _ts(3), status_="rejected")
    scenario.join()

    res = client.post(
        "/api/v1/events",
        json={"name": "Empty", "plan": "starter"},
        headers=scenario.host_headers,
    )
    empty_id = res.json()["id"]
    try:
        events = {
            e["id"]: e
            for e in client.get("/api/v1/events", headers=scenario.host_headers).json()
        }
        mine = events[str(scenario.event_id)]
        assert (mine["photoCount"], mine["videoCount"], mine["guestCount"]) == (1, 1, 1)
        other = events[empty_id]
        assert (other["photoCount"], other["videoCount"], other["guestCount"]) == (0, 0, 0)
    finally:
        event = (
            await scenario.db.execute(select(Event).where(Event.id == uuid.UUID(empty_id)))
        ).scalar_one()
        await scenario.db.delete(event)
        await scenario.db.commit()


# ---------------------------------------------------------------- upload gating (B3)


class FakeStorage:
    def __init__(self, head: dict[str, Any] | Exception | None = None) -> None:
        self.head = head or {"ContentLength": 123, "ContentType": "image/jpeg", "ETag": '"abc"'}

    def generate_presigned_upload_url(self, key: str) -> str:
        return f"https://upload.test/{key}"

    def generate_presigned_multipart_upload_urls(self, **_: Any) -> Any:
        raise AssertionError("not expected")

    def head_object(self, key: str) -> dict[str, Any]:
        if isinstance(self.head, Exception):
            raise self.head
        return self.head

    def complete_multipart_upload(self, key: str, upload_id: str) -> None:
        return None


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> FakeStorage:
    fake = FakeStorage()
    for module in ("uploads", "media"):
        monkeypatch.setattr(f"src.api.v1.{module}.R2StorageService", lambda: fake)
    return fake


@pytest.fixture
def delay(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    monkeypatch.setattr("src.workers.tasks.media.process_image_upload.delay", mock)
    monkeypatch.setattr("src.workers.tasks.media.process_video_upload.delay", mock)
    return mock


async def _set_event(
    s: Scenario, status_: str | None = None, upload_expires_at: datetime | None = None
) -> None:
    event = (
        await s.db.execute(select(Event).where(Event.id == s.event_id))
    ).scalar_one()
    if status_:
        event.status = status_
    if upload_expires_at:
        event.upload_expires_at = upload_expires_at
    await s.db.commit()


def _presign(s: Scenario, headers: dict[str, str]) -> Any:
    return s.client.post(
        "/api/v1/uploads/presign",
        json={
            "eventId": str(s.event_id),
            "files": [{"clientFileId": "f1", "filename": "a.jpg", "sizeBytes": 1000}],
        },
        headers=headers,
    )


def _confirm(s: Scenario, headers: dict[str, str], key: str | None = None, **extra: Any) -> Any:
    return s.client.post(
        "/api/v1/media/confirm",
        json={
            "eventId": str(s.event_id),
            "idempotencyKey": extra.pop("idem", uuid.uuid4().hex),
            "r2ObjectKey": key or f"events/{s.event_id}/originals/f1.jpg",
            **extra,
        },
        headers=headers,
    )


@pytest.mark.asyncio
async def test_presign_allowed_when_event_active(
    scenario: Scenario, storage: FakeStorage
) -> None:
    _, guest_headers = scenario.join()
    assert _presign(scenario, scenario.host_headers).status_code == status.HTTP_200_OK
    assert _presign(scenario, guest_headers).status_code == status.HTTP_200_OK


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["host", "guest"])
async def test_upload_blocked_when_event_not_active(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock, who: str
) -> None:
    _, guest_headers = scenario.join()
    headers = scenario.host_headers if who == "host" else guest_headers
    await _set_event(scenario, status_="pending")

    assert _presign(scenario, headers).status_code == status.HTTP_409_CONFLICT
    assert _confirm(scenario, headers).status_code == status.HTTP_409_CONFLICT
    delay.assert_not_called()


@pytest.mark.asyncio
async def test_upload_blocked_after_upload_window(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    await _set_event(scenario, upload_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    assert _presign(scenario, scenario.host_headers).status_code == status.HTTP_409_CONFLICT
    assert _confirm(scenario, scenario.host_headers).status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_upload_requires_registered_guest_or_host(
    scenario: Scenario, storage: FakeStorage
) -> None:
    unregistered = scenario.guest_headers(uuid.uuid4())
    for headers in (unregistered, scenario.other_headers):
        assert _presign(scenario, headers).status_code == status.HTTP_403_FORBIDDEN
        assert _confirm(scenario, headers).status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_confirm_creates_pending_media_and_enqueues_after_commit(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    _, guest_headers = scenario.join()
    res = _confirm(scenario, guest_headers)

    assert res.status_code == status.HTTP_202_ACCEPTED, res.text
    body = res.json()
    assert body["status"] == "pending_verify"
    assert body["url"] is None and body["thumbnailUrl"] is None
    delay.assert_called_once_with(str(scenario.event_id), body["id"])

    scenario.db.expire_all()
    row = (
        await scenario.db.execute(select(Media).where(Media.id == uuid.UUID(body["id"])))
    ).scalar_one()
    assert row.status == "pending_verify"
    assert row.file_size_bytes == 123 and row.checksum == "abc"


@pytest.mark.asyncio
async def test_confirm_is_idempotent(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    first = _confirm(scenario, scenario.host_headers, idem="same")
    second = _confirm(scenario, scenario.host_headers, idem="same")
    assert first.json()["id"] == second.json()["id"]
    delay.assert_called_once()


@pytest.mark.asyncio
async def test_confirm_rejects_keys_outside_the_event(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    for key in (
        f"events/{uuid.uuid4()}/originals/f1.jpg",
        f"events/{scenario.event_id}/thumbnails/f1.jpg",
        "../../etc/passwd",
    ):
        res = _confirm(scenario, scenario.host_headers, key=key)
        assert res.status_code == status.HTTP_400_BAD_REQUEST
    delay.assert_not_called()


@pytest.mark.asyncio
async def test_confirm_rejects_object_missing_from_storage(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    storage.head = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    res = _confirm(scenario, scenario.host_headers)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    delay.assert_not_called()
    count = (
        await scenario.db.execute(
            select(func.count()).select_from(Media).where(Media.event_id == scenario.event_id)
        )
    ).scalar()
    assert count == 0


@pytest.mark.asyncio
async def test_confirm_surfaces_storage_outage(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    storage.head = ClientError({"Error": {"Code": "InternalError"}}, "HeadObject")
    res = _confirm(scenario, scenario.host_headers)
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    delay.assert_not_called()


@pytest.mark.asyncio
async def test_confirm_rolls_back_when_queue_is_down(
    scenario: Scenario, storage: FakeStorage, delay: MagicMock
) -> None:
    delay.side_effect = ConnectionError("broker down")
    res = _confirm(scenario, scenario.host_headers, idem="retry-me")
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # Nothing is left stuck in "pending_verify" with no job behind it.
    scenario.db.expire_all()
    count = (
        await scenario.db.execute(
            select(func.count()).select_from(Media).where(Media.event_id == scenario.event_id)
        )
    ).scalar()
    assert count == 0

    # The client's retry with the same key then enqueues normally.
    delay.side_effect = None
    retry = _confirm(scenario, scenario.host_headers, idem="retry-me")
    assert retry.status_code == status.HTTP_202_ACCEPTED


# ---------------------------------------------------------------- CORS (B3)


def test_cors_is_not_a_wildcard_with_credentials(client: TestClient) -> None:
    allowed = settings.CORS_ORIGINS[0]
    ok = client.options(
        "/health",
        headers={"Origin": allowed, "Access-Control-Request-Method": "GET"},
    )
    assert ok.headers.get("access-control-allow-origin") == allowed
    assert "access-control-allow-credentials" not in ok.headers

    evil = client.options(
        "/health",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in evil.headers

# ------------------------------------------------- multipart chunk contract (F2)


def test_multipart_part_count_matches_advertised_chunk_size() -> None:
    from src.services.storage import UPLOAD_CHUNK_SIZE_BYTES, R2StorageService

    s3 = MagicMock()
    s3.create_multipart_upload.return_value = {"UploadId": "u-1"}
    s3.generate_presigned_url.side_effect = lambda **kw: (
        f"https://s3/part/{kw['Params']['PartNumber']}"
    )
    service = R2StorageService.__new__(R2StorageService)
    service.s3_client = s3
    service.bucket_name = "b"

    size = 2 * UPLOAD_CHUNK_SIZE_BYTES + 1
    upload_id, parts = service.generate_presigned_multipart_upload_urls("k", size)

    assert upload_id == "u-1"
    assert [p["part_number"] for p in parts] == [1, 2, 3]

    exact_id, exact_parts = service.generate_presigned_multipart_upload_urls(
        "k", 2 * UPLOAD_CHUNK_SIZE_BYTES
    )
    assert len(exact_parts) == 2