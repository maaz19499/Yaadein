"""API tests for /api/v1/invitations (B4).

These use the real database (like the other API tests), so the invitations
migration must be applied first.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.invitations import compute_expires_at
from src.models.event import Event
from src.models.invitation import Invitation
from tests.api.test_events import create_test_user, delete_test_user
from tests.schemas.test_invitation_schemas import base_content

BASE = "/api/v1/invitations"


def _slug(prefix: str = "t") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _future(days: int = 30) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_hit(key: str, window_seconds: int) -> int | None:
        return 1

    monkeypatch.setattr("src.services.rate_limit.hit", fake_hit)


class World:
    """Two users and a way to clean up everything the test created."""

    def __init__(
        self,
        db: AsyncSession,
        owner_id: uuid.UUID,
        owner: dict[str, str],
        other_id: uuid.UUID,
        other: dict[str, str],
    ) -> None:
        self.db = db
        self.owner_id = owner_id
        self.owner = owner
        self.other_id = other_id
        self.other = other

    async def publish(
        self,
        invitation_id: str,
        slug: str,
        *,
        expires_at: datetime | None = None,
        event_id: uuid.UUID | None = None,
        show_pin: bool = False,
    ) -> None:
        row = (
            await self.db.execute(
                select(Invitation).where(Invitation.id == uuid.UUID(invitation_id))
            )
        ).scalar_one()
        row.slug = slug
        row.status = "published"
        row.published_at = datetime.now(timezone.utc)
        row.expires_at = expires_at or (
            datetime.now(timezone.utc) + timedelta(days=100)
        )
        row.event_id = event_id
        row.show_gallery_pin = show_pin
        await self.db.commit()


@pytest.fixture
async def world(db_session: AsyncSession) -> Any:
    owner_id, owner = await create_test_user(db_session, "Owner", "host")
    other_id, other = await create_test_user(db_session, "Other", "host")
    yield World(db_session, owner_id, owner, other_id, other)
    await db_session.rollback()
    await db_session.execute(
        delete(Invitation).where(Invitation.owner_id.in_([owner_id, other_id]))
    )
    await db_session.execute(
        delete(Event).where(Event.host_id.in_([owner_id, other_id]))
    )
    await db_session.commit()
    await delete_test_user(db_session, owner_id)
    await delete_test_user(db_session, other_id)


def create(client: TestClient, headers: dict[str, str], **extra: Any) -> Any:
    body = {"templateId": "wedding-hindu-phere", **extra}
    return client.post(BASE, json=body, headers=headers)


# --- create / read / list -----------------------------------------------------


async def test_requires_login(client: TestClient) -> None:
    assert client.post(
        BASE, json={"templateId": "wedding-hindu-phere"}
    ).status_code in (
        401,
        403,
    )
    assert client.get(BASE).status_code in (401, 403)


async def test_create_draft_and_read_it_back(client: TestClient, world: World) -> None:
    res = create(client, world.owner, content=base_content())
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "draft"
    assert body["slug"] is None
    assert body["language"] == "en"
    assert body["content"]["headline"] == "Aarav & Meher"
    assert body["content"]["rsvp"]["whatsappNumber"] == "919820011223"

    got = client.get(f"{BASE}/{body['id']}", headers=world.owner)
    assert got.status_code == 200
    assert got.json()["id"] == body["id"]


async def test_create_rejects_unknown_template_and_wrong_category(
    client: TestClient, world: World
) -> None:
    assert create(client, world.owner, templateId="nope").status_code == 422
    # wedding content on a birthday template
    res = create(
        client, world.owner, templateId="birthday-dino-safari", content=base_content()
    )
    assert res.status_code == 422


async def test_list_shows_only_my_invitations(client: TestClient, world: World) -> None:
    mine = create(client, world.owner).json()["id"]
    create(client, world.other)
    rows = client.get(BASE, headers=world.owner).json()
    assert [r["id"] for r in rows] == [mine]
    assert "content" not in rows[0]


async def test_other_users_invitation_looks_like_404(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    assert client.get(f"{BASE}/{inv}", headers=world.other).status_code == 404
    assert (
        client.patch(
            f"{BASE}/{inv}", json={"language": "ta"}, headers=world.other
        ).status_code
        == 404
    )
    assert (
        client.put(
            f"{BASE}/{inv}/slug", json={"slug": _slug()}, headers=world.other
        ).status_code
        == 404
    )


# --- update -------------------------------------------------------------------


async def test_patch_changes_only_what_is_sent(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner, content=base_content()).json()["id"]
    res = client.patch(f"{BASE}/{inv}", json={"language": "ta"}, headers=world.owner)
    assert res.status_code == 200
    assert res.json()["language"] == "ta"
    assert res.json()["content"]["headline"] == "Aarav & Meher"


async def test_patch_cannot_set_protected_fields(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    for field, value in [
        ("status", "published"),
        ("slug", "hacked"),
        ("expiresAt", "2099-01-01T00:00:00Z"),
        ("ownerId", str(world.other_id)),
        ("templateId", "wedding-vogue-noir"),
    ]:
        res = client.patch(f"{BASE}/{inv}", json={field: value}, headers=world.owner)
        assert res.status_code == 422, field


async def test_event_date_must_not_be_past_or_over_a_year(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    today = datetime.now(timezone.utc).date()
    ok = client.patch(
        f"{BASE}/{inv}", json={"eventDate": _future(30)}, headers=world.owner
    )
    assert ok.status_code == 200
    past = (today - timedelta(days=1)).isoformat()
    assert (
        client.patch(
            f"{BASE}/{inv}", json={"eventDate": past}, headers=world.owner
        ).status_code
        == 422
    )
    far = (today + timedelta(days=366)).isoformat()
    assert (
        client.patch(
            f"{BASE}/{inv}", json={"eventDate": far}, headers=world.owner
        ).status_code
        == 422
    )
    last_ok = (today + timedelta(days=365)).isoformat()
    assert (
        client.patch(
            f"{BASE}/{inv}", json={"eventDate": last_ok}, headers=world.owner
        ).status_code
        == 200
    )


async def test_event_date_cap_is_measured_from_publishing(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    await world.publish(inv, _slug())
    # published just now, so the cap is today + 365 days
    ok = client.patch(
        f"{BASE}/{inv}", json={"eventDate": _future(300)}, headers=world.owner
    )
    assert ok.status_code == 200
    assert ok.json()["expiresAt"] is not None
    too_far = client.patch(
        f"{BASE}/{inv}", json={"eventDate": _future(400)}, headers=world.owner
    )
    assert too_far.status_code == 422


async def test_published_date_change_moves_the_expiry(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    await world.publish(inv, _slug())
    target = date.fromisoformat(_future(60))
    res = client.patch(
        f"{BASE}/{inv}", json={"eventDate": target.isoformat()}, headers=world.owner
    )
    assert res.status_code == 200
    expected = compute_expires_at(target)
    assert datetime.fromisoformat(res.json()["expiresAt"]) == expected


async def test_event_link_must_be_own_and_active(
    client: TestClient, world: World
) -> None:
    db = world.db
    mine_active = Event(host_id=world.owner_id, slug=_slug("ev"), status="active")
    mine_pending = Event(host_id=world.owner_id, slug=_slug("ev"), status="pending")
    theirs = Event(host_id=world.other_id, slug=_slug("ev"), status="active")
    db.add_all([mine_active, mine_pending, theirs])
    await db.commit()

    inv = create(client, world.owner).json()["id"]

    def link(event_id: uuid.UUID | None) -> Any:
        return client.patch(
            f"{BASE}/{inv}",
            json={"eventId": str(event_id) if event_id else None},
            headers=world.owner,
        )

    assert link(mine_active.id).status_code == 200
    assert link(mine_pending.id).status_code == 409
    assert link(theirs.id).status_code == 404
    assert link(uuid.uuid4()).status_code == 404
    unlinked = link(None)
    assert unlinked.status_code == 200
    assert unlinked.json()["eventId"] is None


# --- slug ---------------------------------------------------------------------


async def test_slug_check_rules(client: TestClient, world: World) -> None:
    def check(slug: str, **params: str) -> Any:
        return client.get(
            f"{BASE}/slug-check",
            params={"slug": slug, **params},
            headers=world.owner,
        ).json()

    assert check(_slug())["available"] is True
    for bad in ("ab", "admin", "-no-", "a--b", "Has Space", "dashboard", "api"):
        result = check(bad)
        assert result["available"] is False, bad
        assert result["reason"], bad


async def test_claiming_a_slug_and_conflicts(client: TestClient, world: World) -> None:
    slug = _slug()
    a = create(client, world.owner).json()["id"]
    b = create(client, world.other).json()["id"]

    first = client.put(f"{BASE}/{a}/slug", json={"slug": slug}, headers=world.owner)
    assert first.status_code == 200
    assert first.json()["slug"] == slug

    # normalised input finds the same name
    taken = client.get(
        f"{BASE}/slug-check", params={"slug": slug.upper()}, headers=world.other
    ).json()
    assert taken["available"] is False
    assert taken["reason"] == "This name is already taken."

    clash = client.put(f"{BASE}/{b}/slug", json={"slug": slug}, headers=world.other)
    assert clash.status_code == 409

    # the holder can re-check its own name
    own = client.get(
        f"{BASE}/slug-check",
        params={"slug": slug, "invitationId": a},
        headers=world.owner,
    ).json()
    assert own["available"] is True


async def test_stale_unpaid_reservation_is_released(
    client: TestClient, world: World
) -> None:
    slug = _slug()
    a = create(client, world.owner).json()["id"]
    b = create(client, world.other).json()["id"]
    assert (
        client.put(
            f"{BASE}/{a}/slug", json={"slug": slug}, headers=world.owner
        ).status_code
        == 200
    )

    row = (
        await world.db.execute(select(Invitation).where(Invitation.id == uuid.UUID(a)))
    ).scalar_one()
    row.slug_reserved_at = datetime.now(timezone.utc) - timedelta(minutes=31)
    await world.db.commit()

    available = client.get(
        f"{BASE}/slug-check", params={"slug": slug}, headers=world.other
    ).json()
    assert available["available"] is True

    claim = client.put(f"{BASE}/{b}/slug", json={"slug": slug}, headers=world.other)
    assert claim.status_code == 200
    old = client.get(f"{BASE}/{a}", headers=world.owner).json()
    assert old["slug"] is None
    assert old["status"] == "draft"


async def test_published_slug_never_expires_from_a_reservation(
    client: TestClient, world: World
) -> None:
    slug = _slug()
    a = create(client, world.owner).json()["id"]
    await world.publish(a, slug)
    row = (
        await world.db.execute(select(Invitation).where(Invitation.id == uuid.UUID(a)))
    ).scalar_one()
    row.slug_reserved_at = datetime.now(timezone.utc) - timedelta(days=5)
    await world.db.commit()

    b = create(client, world.other).json()["id"]
    clash = client.put(f"{BASE}/{b}/slug", json={"slug": slug}, headers=world.other)
    assert clash.status_code == 409


async def test_slug_is_locked_after_publishing(
    client: TestClient, world: World
) -> None:
    a = create(client, world.owner).json()["id"]
    await world.publish(a, _slug())
    res = client.put(f"{BASE}/{a}/slug", json={"slug": _slug()}, headers=world.owner)
    assert res.status_code == 409


async def test_invalid_slug_is_rejected_on_claim(
    client: TestClient, world: World
) -> None:
    a = create(client, world.owner).json()["id"]
    for bad in ("ab", "admin", "A B", "x" * 41):
        res = client.put(f"{BASE}/{a}/slug", json={"slug": bad}, headers=world.owner)
        assert res.status_code == 422, bad


async def test_slug_check_is_rate_limited(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def too_many(key: str, window_seconds: int) -> int | None:
        return 10_000

    monkeypatch.setattr("src.services.rate_limit.hit", too_many)
    res = client.get(
        f"{BASE}/slug-check", params={"slug": _slug()}, headers=world.owner
    )
    assert res.status_code == 429
    assert "Retry-After" in res.headers


# --- public read --------------------------------------------------------------


async def test_public_read_needs_a_published_invitation(
    client: TestClient, world: World
) -> None:
    slug = _slug()
    inv = create(client, world.owner, content=base_content()).json()["id"]
    client.put(f"{BASE}/{inv}/slug", json={"slug": slug}, headers=world.owner)

    assert client.get(f"{BASE}/public/{slug}").status_code == 404  # draft
    assert client.get(f"{BASE}/public/does-not-exist").status_code == 404

    await world.publish(inv, slug)
    res = client.get(f"{BASE}/public/{slug}")
    assert res.status_code == 200
    body = res.json()
    assert body["slug"] == slug
    assert body["templateId"] == "wedding-hindu-phere"
    assert body["content"]["headline"] == "Aarav & Meher"
    assert "ownerId" not in body and "status" not in body and "id" not in body
    assert "max-age" in res.headers["Cache-Control"]
    # no login needed, and the lookup ignores case
    assert client.get(f"{BASE}/public/{slug.upper()}").status_code == 200


async def test_public_read_is_404_once_expired_or_taken_down(
    client: TestClient, world: World
) -> None:
    slug = _slug()
    inv = create(client, world.owner, content=base_content()).json()["id"]
    await world.publish(
        inv, slug, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    assert client.get(f"{BASE}/public/{slug}").status_code == 404

    await world.publish(inv, slug)
    assert client.get(f"{BASE}/public/{slug}").status_code == 200
    row = (
        await world.db.execute(
            select(Invitation).where(Invitation.id == uuid.UUID(inv))
        )
    ).scalar_one()
    row.status = "unpublished"
    await world.db.commit()
    assert client.get(f"{BASE}/public/{slug}").status_code == 404


async def test_taken_down_invitation_cannot_be_edited(
    client: TestClient, world: World
) -> None:
    inv = create(client, world.owner).json()["id"]
    row = (
        await world.db.execute(
            select(Invitation).where(Invitation.id == uuid.UUID(inv))
        )
    ).scalar_one()
    row.status = "unpublished"
    await world.db.commit()
    res = client.patch(f"{BASE}/{inv}", json={"language": "ta"}, headers=world.owner)
    assert res.status_code == 409


async def test_public_gallery_pin_visibility(client: TestClient, world: World) -> None:
    db = world.db
    event = Event(
        host_id=world.owner_id, slug=_slug("ev"), status="active", guest_pin="4821"
    )
    db.add(event)
    await db.commit()

    slug = _slug()
    inv = create(client, world.owner, content=base_content()).json()["id"]
    await world.publish(inv, slug, event_id=event.id, show_pin=False)

    hidden = client.get(f"{BASE}/public/{slug}").json()
    assert hidden["galleryEventSlug"] == event.slug
    assert hidden["galleryPin"] is None
    assert "4821" not in str(hidden)

    await world.publish(inv, slug, event_id=event.id, show_pin=True)
    shown = client.get(f"{BASE}/public/{slug}").json()
    assert shown["galleryPin"] == "4821"
    assert shown["content"]["yaadeinGallery"]["eventSlug"] == event.slug


async def test_public_read_hides_an_event_that_is_no_longer_active(
    client: TestClient, world: World
) -> None:
    db = world.db
    event = Event(
        host_id=world.owner_id, slug=_slug("ev"), status="active", guest_pin="1111"
    )
    db.add(event)
    await db.commit()
    slug = _slug()
    inv = create(client, world.owner, content=base_content()).json()["id"]
    await world.publish(inv, slug, event_id=event.id, show_pin=True)

    event.status = "expired"
    await db.commit()
    body = client.get(f"{BASE}/public/{slug}").json()
    assert body["galleryEventSlug"] is None
    assert body["galleryPin"] is None
    assert "1111" not in str(body)


async def test_pin_is_never_stored_in_content(client: TestClient, world: World) -> None:
    payload = base_content()
    payload["yaadeinGallery"]["guestPin"] = "9999"
    res = create(client, world.owner, content=payload)
    assert res.status_code == 422
