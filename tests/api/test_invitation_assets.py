"""Invitation photos (B4b): upload, replace, delete, limits and who can see what.

R2 and Rekognition are replaced by fakes, so these tests need only the database.
"""

import io
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models.invitation import Invitation
from src.models.invitation_asset import InvitationAsset
from src.models.payment import Payment
from src.schemas.invitation import MAX_GALLERY_ASSETS
from src.services.invitation_images import MAX_UPLOAD_BYTES
from tests.api.test_events import create_test_user, delete_test_user
from tests.schemas.test_invitation_schemas import base_content

BASE = "/api/v1/invitations"


def jpeg_bytes(size: tuple[int, int] = (1600, 1000)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (180, 60, 60)).save(buf, format="JPEG")
    return buf.getvalue()


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_uploads = False

    def upload_bytes(self, data: bytes, object_key: str, content_type: str) -> None:
        if self.fail_uploads:
            raise RuntimeError("storage is down")
        assert content_type == "image/webp"
        self.objects[object_key] = data

    def delete_object(self, object_key: str) -> None:
        self.objects.pop(object_key, None)


class FakeModeration:
    safe = True
    broken = False
    seen: list[bytes] = []

    def is_image_safe(self, image_bytes: bytes) -> bool:
        if FakeModeration.broken:
            raise RuntimeError("rekognition unavailable")
        FakeModeration.seen.append(image_bytes)
        return FakeModeration.safe


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> FakeStorage:
    storage = FakeStorage()
    monkeypatch.setattr("src.api.v1.invitations.R2StorageService", lambda: storage)
    monkeypatch.setattr("src.api.v1.invitations.ModerationService", FakeModeration)
    FakeModeration.safe = True
    FakeModeration.broken = False
    FakeModeration.seen = []

    async def fake_hit(key: str, window_seconds: int) -> int | None:
        return 1

    monkeypatch.setattr("src.services.rate_limit.hit", fake_hit)
    return storage


class Studio:
    def __init__(
        self,
        client: TestClient,
        db: AsyncSession,
        owner: dict[str, str],
        other: dict[str, str],
    ) -> None:
        self.client = client
        self.db = db
        self.owner = owner
        self.other = other

    def draft(self, headers: dict[str, str] | None = None) -> str:
        res = self.client.post(
            BASE,
            json={"templateId": "wedding-hindu-phere", "content": base_content()},
            headers=headers or self.owner,
        )
        assert res.status_code == 201, res.text
        return str(res.json()["id"])

    def upload(
        self,
        inv: str,
        kind: str = "portrait",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        name: str = "photo.jpg",
        content_type: str = "image/jpeg",
    ) -> Any:
        return self.client.post(
            f"{BASE}/{inv}/assets",
            data={"kind": kind},
            files={
                "file": (name, data if data is not None else jpeg_bytes(), content_type)
            },
            headers=headers or self.owner,
        )

    def use_portrait(self, inv: str, asset_id: str) -> Any:
        content = base_content()
        content["honorees"]["photoAssetId"] = asset_id
        return self.client.patch(
            f"{BASE}/{inv}", json={"content": content}, headers=self.owner
        )

    def use_gallery(self, inv: str, asset_ids: list[str]) -> Any:
        content = base_content()
        content["story"] = _story()
        content["story"]["galleryAssetIds"] = asset_ids
        return self.client.patch(
            f"{BASE}/{inv}", json={"content": content}, headers=self.owner
        )

    async def assets(self, inv: str) -> list[InvitationAsset]:
        result = await self.db.execute(
            select(InvitationAsset)
            .where(InvitationAsset.invitation_id == uuid.UUID(inv))
            .execution_options(populate_existing=True)
        )
        return list(result.scalars().all())

    async def row(self, inv: str) -> Invitation:
        result = await self.db.execute(
            select(Invitation)
            .where(Invitation.id == uuid.UUID(inv))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one()


def _story() -> dict[str, Any]:
    from tests.schemas.test_invitation_schemas import story

    return story()


@pytest.fixture
async def studio(
    client: TestClient, db_session: AsyncSession
) -> AsyncGenerator[Studio, None]:
    owner_id, owner = await create_test_user(db_session, "Photographer", "host")
    other_id, other = await create_test_user(db_session, "Neighbour", "host")
    yield Studio(client, db_session, owner, other)
    await db_session.rollback()
    ids = [owner_id, other_id]
    await db_session.execute(delete(Payment).where(Payment.user_id.in_(ids)))
    await db_session.execute(delete(Invitation).where(Invitation.owner_id.in_(ids)))
    await db_session.commit()
    await delete_test_user(db_session, owner_id)
    await delete_test_user(db_session, other_id)


# --- upload -------------------------------------------------------------------


async def test_portrait_upload_stores_a_webp_and_a_row(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    res = studio.upload(inv)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["kind"] == "portrait"
    assert body["url"].endswith(f"invitations/{inv}/images/{body['id']}.webp")
    assert 0 < body["width"] <= 1200

    key = f"invitations/{inv}/images/{body['id']}.webp"
    assert fakes.objects[key][:4] == b"RIFF"  # a WebP file
    (row,) = await studio.assets(inv)
    assert row.object_key == key
    assert row.size_bytes == len(fakes.objects[key])


async def test_moderation_gets_a_jpeg_not_the_original_upload(studio: Studio) -> None:
    studio.upload(studio.draft())
    (sent,) = FakeModeration.seen
    assert sent[:3] == b"\xff\xd8\xff"  # JPEG, which is what Rekognition reads


async def test_owner_view_resolves_the_portrait_url(studio: Studio) -> None:
    inv = studio.draft()
    asset = studio.upload(inv).json()
    saved = studio.use_portrait(inv, asset["id"])
    assert saved.status_code == 200, saved.text
    assert saved.json()["assets"]["photoUrl"] == asset["url"]
    assert (
        studio.client.get(f"{BASE}/{inv}", headers=studio.owner).json()["assets"][
            "photoUrl"
        ]
        == asset["url"]
    )


async def test_gallery_photos_keep_their_order(studio: Studio) -> None:
    inv = studio.draft()
    first = studio.upload(inv, "gallery").json()
    second = studio.upload(inv, "gallery").json()
    saved = studio.use_gallery(inv, [second["id"], first["id"]])
    assert saved.status_code == 200, saved.text
    assert saved.json()["assets"]["galleryUrls"] == [second["url"], first["url"]]


async def test_new_portrait_replaces_the_old_one(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    old = studio.upload(inv).json()
    new = studio.upload(inv).json()
    assert old["id"] != new["id"]

    (row,) = await studio.assets(inv)
    assert str(row.id) == new["id"]
    keys = set(fakes.objects)
    assert keys == {f"invitations/{inv}/images/{new['id']}.webp"}


async def test_public_page_shows_photo_urls_after_publishing(studio: Studio) -> None:
    inv = studio.draft()
    asset = studio.upload(inv).json()
    studio.use_portrait(inv, asset["id"])
    slug = f"ph-{uuid.uuid4().hex[:10]}"
    studio.client.put(f"{BASE}/{inv}/slug", json={"slug": slug}, headers=studio.owner)
    row = await studio.row(inv)
    row.status = "published"
    row.published_at = datetime.now(timezone.utc)
    row.expires_at = datetime.now(timezone.utc) + timedelta(days=90)
    await studio.db.commit()

    page = studio.client.get(f"{BASE}/public/{slug}")
    assert page.status_code == 200
    assert page.json()["assets"]["photoUrl"] == asset["url"]


# --- what the owner cannot do -------------------------------------------------


async def test_other_users_cannot_upload_to_my_invitation(studio: Studio) -> None:
    inv = studio.draft()
    res = studio.upload(inv, headers=studio.other)
    assert res.status_code == 404
    assert await studio.assets(inv) == []


async def test_cannot_use_a_photo_that_belongs_to_another_invitation(
    studio: Studio,
) -> None:
    mine = studio.draft()
    theirs = studio.draft(studio.other)
    stolen = studio.upload(theirs, headers=studio.other).json()

    res = studio.use_portrait(mine, stolen["id"])
    assert res.status_code == 422
    assert "portrait" in res.json()["detail"]


async def test_cannot_name_a_photo_that_does_not_exist(studio: Studio) -> None:
    inv = studio.draft()
    res = studio.use_portrait(inv, str(uuid.uuid4()))
    assert res.status_code == 422


async def test_a_gallery_photo_cannot_be_used_as_the_portrait(studio: Studio) -> None:
    inv = studio.draft()
    gallery = studio.upload(inv, "gallery").json()
    assert studio.use_portrait(inv, gallery["id"]).status_code == 422


async def test_a_new_draft_cannot_name_a_photo(studio: Studio) -> None:
    content = base_content()
    content["honorees"]["photoAssetId"] = str(uuid.uuid4())
    res = studio.client.post(
        BASE,
        json={"templateId": "wedding-hindu-phere", "content": content},
        headers=studio.owner,
    )
    assert res.status_code == 422


async def test_taken_down_invitation_cannot_get_photos(studio: Studio) -> None:
    inv = studio.draft()
    row = await studio.row(inv)
    row.status = "unpublished"
    await studio.db.commit()
    assert studio.upload(inv).status_code == 409


async def test_unknown_kind_is_rejected(studio: Studio) -> None:
    assert studio.upload(studio.draft(), "banner").status_code == 422


# --- limits -------------------------------------------------------------------


async def test_gallery_is_limited_to_six_photos(studio: Studio) -> None:
    inv = studio.draft()
    for _ in range(MAX_GALLERY_ASSETS):
        assert studio.upload(inv, "gallery").status_code == 201
    res = studio.upload(inv, "gallery")
    assert res.status_code == 409
    assert len(await studio.assets(inv)) == MAX_GALLERY_ASSETS


async def test_total_photos_per_account_are_capped(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "INVITATION_ASSETS_PER_USER_LIMIT", 2)
    first, second = studio.draft(), studio.draft()
    assert studio.upload(first).status_code == 201
    assert studio.upload(second).status_code == 201
    res = studio.upload(first, "gallery")
    assert res.status_code == 409
    assert "limit" in res.json()["detail"]


async def test_uploads_are_rate_limited(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def too_many(key: str, window_seconds: int) -> int | None:
        return settings.INVITATION_UPLOAD_RATE_LIMIT + 1

    monkeypatch.setattr("src.services.rate_limit.hit", too_many)
    inv = studio.draft()
    res = studio.upload(inv)
    assert res.status_code == 429
    assert res.headers["Retry-After"]
    assert await studio.assets(inv) == []


async def test_oversized_file_is_refused(studio: Studio) -> None:
    res = studio.upload(studio.draft(), data=b"\x00" * (MAX_UPLOAD_BYTES + 10))
    assert res.status_code == 413


# --- bad files ----------------------------------------------------------------


async def test_the_client_content_type_is_not_trusted(studio: Studio) -> None:
    # A web page labelled image/jpeg is refused ...
    html = studio.upload(
        studio.draft(), data=b"<html></html>", name="x.jpg", content_type="image/jpeg"
    )
    assert html.status_code == 422
    # ... and a real JPEG labelled as something else is accepted.
    real = studio.upload(
        studio.draft(), data=jpeg_bytes(), name="x.txt", content_type="text/plain"
    )
    assert real.status_code == 201


async def test_heic_is_refused_with_a_clear_message(studio: Studio) -> None:
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    res = studio.upload(
        studio.draft(), data=heic, name="IMG_1.HEIC", content_type="image/heic"
    )
    assert res.status_code == 422
    assert "JPEG, PNG or WebP" in res.json()["detail"]


async def test_failed_uploads_leave_nothing_behind(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    studio.upload(inv, data=b"nope")
    assert fakes.objects == {}
    assert await studio.assets(inv) == []


# --- moderation and storage failures ------------------------------------------


async def test_unsafe_photo_is_refused_and_not_stored(
    studio: Studio, fakes: FakeStorage
) -> None:
    FakeModeration.safe = False
    inv = studio.draft()
    res = studio.upload(inv)
    assert res.status_code == 422
    assert fakes.objects == {}
    assert await studio.assets(inv) == []


async def test_photo_is_refused_when_moderation_is_down(
    studio: Studio, fakes: FakeStorage
) -> None:
    FakeModeration.broken = True
    inv = studio.draft()
    res = studio.upload(inv)
    assert res.status_code == 503
    assert fakes.objects == {}
    assert await studio.assets(inv) == []


async def test_storage_failure_leaves_no_row_and_keeps_the_old_portrait(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    old = studio.upload(inv).json()
    fakes.fail_uploads = True
    res = studio.upload(inv)
    assert res.status_code == 502
    (row,) = await studio.assets(inv)
    assert str(row.id) == old["id"]
    assert f"invitations/{inv}/images/{old['id']}.webp" in fakes.objects


# --- delete -------------------------------------------------------------------


async def test_delete_removes_the_file_the_row_and_the_reference(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    asset = studio.upload(inv).json()
    studio.use_portrait(inv, asset["id"])

    res = studio.client.delete(
        f"{BASE}/{inv}/assets/{asset['id']}", headers=studio.owner
    )
    assert res.status_code == 204
    assert fakes.objects == {}
    assert await studio.assets(inv) == []

    owner_view = studio.client.get(f"{BASE}/{inv}", headers=studio.owner).json()
    assert "photoAssetId" not in owner_view["content"]["honorees"]
    assert owner_view["assets"]["photoUrl"] is None


async def test_delete_takes_a_photo_out_of_the_gallery_only(studio: Studio) -> None:
    inv = studio.draft()
    keep = studio.upload(inv, "gallery").json()
    drop = studio.upload(inv, "gallery").json()
    studio.use_gallery(inv, [keep["id"], drop["id"]])

    studio.client.delete(f"{BASE}/{inv}/assets/{drop['id']}", headers=studio.owner)
    view = studio.client.get(f"{BASE}/{inv}", headers=studio.owner).json()
    assert view["content"]["story"]["galleryAssetIds"] == [keep["id"]]
    assert view["assets"]["galleryUrls"] == [keep["url"]]


async def test_other_users_cannot_delete_my_photo(
    studio: Studio, fakes: FakeStorage
) -> None:
    inv = studio.draft()
    asset = studio.upload(inv).json()
    res = studio.client.delete(
        f"{BASE}/{inv}/assets/{asset['id']}", headers=studio.other
    )
    assert res.status_code == 404
    assert len(fakes.objects) == 1


async def test_a_photo_id_from_another_invitation_is_not_found(studio: Studio) -> None:
    mine, theirs = studio.draft(), studio.draft(studio.other)
    asset = studio.upload(theirs, headers=studio.other).json()
    res = studio.client.delete(
        f"{BASE}/{mine}/assets/{asset['id']}", headers=studio.owner
    )
    assert res.status_code == 404
    assert len(await studio.assets(theirs)) == 1


async def test_deleting_the_invitation_removes_its_photo_rows(studio: Studio) -> None:
    inv = studio.draft()
    studio.upload(inv)
    row = await studio.row(inv)
    await studio.db.delete(row)
    await studio.db.commit()
    count = (
        await studio.db.execute(
            select(func.count())
            .select_from(InvitationAsset)
            .where(InvitationAsset.invitation_id == uuid.UUID(inv))
        )
    ).scalar_one()
    assert count == 0
