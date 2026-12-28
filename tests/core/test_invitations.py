from datetime import date, datetime, timedelta, timezone

import pytest

from src.core.invitations import (
    ALLOWED_LANGUAGES,
    ALLOWED_TEMPLATE_IDS,
    INVITATION_MAX_DAYS_AHEAD,
    INVITATION_RETENTION_DAYS,
    PAYMENT_HOLD_MINUTES,
    RESERVED_SLUGS,
    compute_expires_at,
    event_date_error,
    is_allowed_language,
    is_allowed_template,
    is_expired,
    is_valid_slug,
    normalize_slug,
    payment_hold_reserved_at,
    reservation_is_stale,
    slug_error,
    template_category,
)
from src.core.plans import INVITATION_PRICE_PAISE


def test_price_is_1499_rupees_in_paise() -> None:
    assert INVITATION_PRICE_PAISE == 149900


@pytest.mark.parametrize(
    "slug",
    ["abc", "aarav-and-meera", "a1b", "2027-wedding", "a" * 40, "x-y-z"],
)
def test_valid_slugs(slug: str) -> None:
    assert slug_error(slug) is None
    assert is_valid_slug(slug)


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "ab",
        "a" * 41,
        "-abc",
        "abc-",
        "ABC",
        "has space",
        "under_score",
        "dot.dot",
        "a--b",
        "unicode-é",
        "../etc",
        "a/b",
    ],
)
def test_invalid_slugs(slug: str) -> None:
    assert slug_error(slug) is not None
    assert not is_valid_slug(slug)


@pytest.mark.parametrize("slug", sorted(RESERVED_SLUGS))
def test_reserved_slugs_are_rejected_when_otherwise_valid(slug: str) -> None:
    error = slug_error(slug)
    assert error is not None


def test_reserved_list_covers_the_names_in_the_plan() -> None:
    for name in (
        "admin",
        "api",
        "www",
        "yaadein",
        "login",
        "signup",
        "dashboard",
        "i",
        "e",
    ):
        assert name in RESERVED_SLUGS


def test_normalize_slug_trims_and_lowercases() -> None:
    assert normalize_slug("  Aarav-Meera  ") == "aarav-meera"


def test_templates_and_languages() -> None:
    assert is_allowed_template("wedding-hindu-phere")
    assert is_allowed_template("birthday-dino-safari")
    assert not is_allowed_template("graduation-classic")
    assert not is_allowed_template("")
    assert len(ALLOWED_TEMPLATE_IDS) == 27
    assert ALLOWED_LANGUAGES == {"en", "kn", "ta", "te", "ml"}
    assert is_allowed_language("ta")
    assert not is_allowed_language("hi")
    assert not is_allowed_language("EN")


def test_expiry_is_180_days_after_the_event_day() -> None:
    event_day = date(2027, 5, 3)
    expires = compute_expires_at(event_day)
    assert expires.tzinfo is not None
    assert expires.utcoffset() == timedelta(0)
    # Live for the whole of day 180, gone from the next midnight.
    assert expires.date() == event_day + timedelta(days=INVITATION_RETENTION_DAYS + 1)
    assert (expires.hour, expires.minute, expires.second) == (0, 0, 0)


def test_is_expired_boundaries() -> None:
    expires = compute_expires_at(date(2027, 5, 3))
    assert not is_expired(expires, expires - timedelta(seconds=1))
    assert is_expired(expires, expires)
    assert is_expired(expires, expires + timedelta(days=1))
    assert not is_expired(None, expires)


def test_event_date_cap_uses_the_anchor() -> None:
    anchor = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    assert event_date_error(date(2026, 12, 26), anchor) is None
    assert event_date_error(date(2026, 12, 25), anchor) is not None
    last_ok = date(2026, 12, 26) + timedelta(days=INVITATION_MAX_DAYS_AHEAD)
    assert event_date_error(last_ok, anchor) is None
    assert event_date_error(last_ok + timedelta(days=1), anchor) is not None


def test_event_date_cap_converts_the_anchor_to_utc() -> None:
    # 23:30 on 26 Dec in UTC-5 is already 27 Dec in UTC.
    ist_like = timezone(timedelta(hours=-5))
    anchor = datetime(2026, 12, 26, 23, 30, tzinfo=ist_like)
    assert event_date_error(date(2026, 12, 26), anchor) is not None
    assert event_date_error(date(2026, 12, 27), anchor) is None


def test_template_category_is_the_id_prefix() -> None:
    assert template_category("wedding-hindu-phere") == "wedding"
    assert template_category("birthday-dino-safari") == "birthday"
    for template_id in ALLOWED_TEMPLATE_IDS:
        assert template_category(template_id) in {"wedding", "birthday"}


def test_reservation_lapses_after_30_minutes_for_unpaid_only() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    fresh = now - timedelta(minutes=29, seconds=59)
    stale = now - timedelta(minutes=30)
    for status in ("draft", "pending_payment"):
        assert not reservation_is_stale(status, fresh, now)
        assert reservation_is_stale(status, stale, now)
        assert reservation_is_stale(status, None, now)
    for status in ("published", "unpublished"):
        assert not reservation_is_stale(status, stale, now)
        assert not reservation_is_stale(status, None, now)


def test_payment_hold_lasts_three_hours() -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    held = payment_hold_reserved_at(now)
    just_before = now + timedelta(minutes=PAYMENT_HOLD_MINUTES - 1)
    at_limit = now + timedelta(minutes=PAYMENT_HOLD_MINUTES)
    assert not reservation_is_stale("pending_payment", held, now)
    assert not reservation_is_stale("pending_payment", held, just_before)
    assert reservation_is_stale("pending_payment", held, at_limit)
