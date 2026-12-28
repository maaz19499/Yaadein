"""Tests for the invitation schemas. No database or HTTP needed."""

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from src.schemas.invitation import (
    ALLOWED_OPENING_VIDEO_IDS,
    InvitationCreate,
    InvitationOwnerResponse,
    InvitationPublicResponse,
    InvitationUpdate,
    InviteContent,
    SlugRequest,
    normalize_whatsapp_number,
)

ASSET_ID = "123e4567-e89b-12d3-a456-426614174000"


def base_content() -> dict[str, Any]:
    """A valid payload in the camelCase shape the UI sends (matches DEFAULT_INVITE_DATA)."""
    return {
        "eventCategory": "wedding",
        "eyebrow": "TOGETHER WITH THEIR FAMILIES",
        "sacredVerse": "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ",
        "headline": "Aarav & Meher",
        "subheadline": "Request the honour of your presence",
        "hostsLine": "Mrs. & Mr. Kapoor · Jaipur",
        "invitationMessage": "With grateful hearts, we invite you to celebrate.",
        "honorees": {
            "primaryName": "Meher Qureshi",
            "secondaryName": "Aarav Kapoor",
            "monogram": "M & A",
        },
        "primaryDateISO": "2027-11-28T19:00:00+05:30",
        "displayDate": "Saturday, 28 November 2027",
        "displayTime": "7:00 PM Onwards",
        "venue": {
            "name": "Rambagh Palace Lawns",
            "addressLine1": "Bhawani Singh Road",
            "city": "Jaipur",
            "mapQueryOrUrl": "Rambagh Palace Jaipur",
        },
        "itinerary": [
            {
                "id": "ceremony",
                "title": "Wedding Ceremony",
                "date": "Saturday, 28 Nov",
                "time": "7:00 PM",
                "venueName": "Rambagh Palace Lawns",
                "address": "Jaipur",
            }
        ],
        "dressCode": {"title": "Royal", "swatches": ["#14362B", "#D4A853"]},
        "registry": [{"label": "Honeymoon Fund", "url": "https://yaadein.online"}],
        "rsvp": {
            "enabled": True,
            "deadlineText": "RSVP by 10 Nov",
            "whatsappNumber": "+91 98200 11223",
        },
        "yaadeinGallery": {"enabled": False, "ctaLabel": "", "subtitle": ""},
        "audio": {"enabled": False, "trackLabel": ""},
        "closing": {
            "heading": "With Love",
            "note": "Thank you",
            "signature": "The Families",
        },
    }


def story() -> dict[str, Any]:
    chapters = {
        key: "x"
        for key in (
            "countdownEyebrow countdownScript countdownQuote whereScript venueBlurb "
            "galleryScript galleryQuote scheduleScript dressScript dressSubtitle "
            "stayScript giftScript faqScript closingScript closingNote"
        ).split()
    }
    return {
        "scheduleDays": [
            {
                "day": "Friday",
                "events": [
                    {"time": "19:30", "title": "Welcome", "description": "Drinks"}
                ],
            }
        ],
        "womenAttire": "Dresses",
        "menAttire": "Suits",
        "hotels": [{"name": "Hotel", "tag": "5 min", "description": "Nice"}],
        "faqs": [{"question": "Where?", "answer": "Here"}],
        "giftNote": "Thanks",
        "directGiftDetails": "UPI",
        "chapters": chapters,
    }


def parse(payload: dict[str, Any]) -> InviteContent:
    return InviteContent.model_validate(payload)


def test_valid_content_is_accepted() -> None:
    content = parse(base_content())
    assert content.headline == "Aarav & Meher"
    assert content.rsvp.whatsapp_number == "919820011223"


def test_content_round_trips_to_camel_case() -> None:
    dumped = parse(base_content()).model_dump(by_alias=True, exclude_none=True)
    assert (
        dumped["primaryDateISO"] == "2027-11-28T19:00:00+05:30"
        or "primaryDateIso" in dumped
    )
    assert "honorees" in dumped
    assert "photoUrl" not in dumped["honorees"]


def test_cinematic_story_is_accepted() -> None:
    payload = base_content()
    payload["story"] = story()
    assert parse(payload).story is not None


def test_unknown_top_level_field_is_rejected() -> None:
    payload = base_content()
    payload["isAdmin"] = True
    with pytest.raises(ValidationError):
        parse(payload)


def test_unknown_nested_field_is_rejected() -> None:
    payload = base_content()
    payload["venue"]["secret"] = "x"
    with pytest.raises(ValidationError):
        parse(payload)


def test_client_sent_photo_url_is_rejected() -> None:
    payload = base_content()
    payload["honorees"]["photoUrl"] = "https://evil.example/x.jpg"
    with pytest.raises(ValidationError):
        parse(payload)


def test_gallery_event_slug_and_pin_cannot_be_set_by_the_client() -> None:
    for field in ("eventSlug", "guestPin"):
        payload = base_content()
        payload["yaadeinGallery"][field] = "1234"
        with pytest.raises(ValidationError):
            parse(payload)


def test_photo_asset_id_must_look_like_an_id() -> None:
    payload = base_content()
    payload["honorees"]["photoAssetId"] = ASSET_ID
    assert parse(payload).honorees.photo_asset_id == ASSET_ID
    payload["honorees"]["photoAssetId"] = "../../etc/passwd"
    with pytest.raises(ValidationError):
        parse(payload)


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "http://yaadein.online",
        "data:text/html;base64,AAAA",
        "//evil.example",
        "ftp://x.example",
        "https://has space.example",
        "https://x.example/<script>",
        "",
    ],
)
def test_registry_links_must_be_https(url: str) -> None:
    payload = base_content()
    payload["registry"] = [{"label": "Fund", "url": url}]
    with pytest.raises(ValidationError):
        parse(payload)


def test_https_link_with_path_is_accepted() -> None:
    payload = base_content()
    payload["registry"] = [{"label": "Fund", "url": "https://example.com/a/b?c=d"}]
    assert parse(payload).registry[0].url == "https://example.com/a/b?c=d"


@pytest.mark.parametrize(
    ("path", "limit"),
    [("headline", 80), ("subheadline", 300), ("invitationMessage", 600)],
)
def test_top_level_text_limits(path: str, limit: int) -> None:
    payload = base_content()
    payload[path] = "a" * limit
    parse(payload)
    payload[path] = "a" * (limit + 1)
    with pytest.raises(ValidationError):
        parse(payload)


def test_control_characters_are_rejected() -> None:
    payload = base_content()
    payload["headline"] = "Aarav\x00 & Meher"
    with pytest.raises(ValidationError):
        parse(payload)


def test_newlines_and_tabs_are_allowed_in_text() -> None:
    payload = base_content()
    payload["invitationMessage"] = "Line one\nLine two\tend"
    parse(payload)


def test_list_size_limits() -> None:
    payload = base_content()
    payload["registry"] = [{"label": "x", "url": "https://a.example"}] * 6
    with pytest.raises(ValidationError):
        parse(payload)

    payload = base_content()
    payload["itinerary"] = copy.deepcopy(base_content()["itinerary"]) * 13
    with pytest.raises(ValidationError):
        parse(payload)


def test_story_limits_match_the_ui() -> None:
    def with_story(mutate: Any) -> dict[str, Any]:
        payload = base_content()
        payload["story"] = story()
        mutate(payload["story"])
        return payload

    parse(with_story(lambda s: s.update(scheduleDays=s["scheduleDays"] * 8)))
    with pytest.raises(ValidationError):
        parse(with_story(lambda s: s.update(scheduleDays=s["scheduleDays"] * 9)))
    with pytest.raises(ValidationError):
        parse(with_story(lambda s: s.update(hotels=s["hotels"] * 9)))
    with pytest.raises(ValidationError):
        parse(with_story(lambda s: s.update(faqs=s["faqs"] * 11)))
    with pytest.raises(ValidationError):
        parse(with_story(lambda s: s["faqs"][0].update(answer="a" * 601)))
    with pytest.raises(ValidationError):
        parse(
            with_story(
                lambda s: s["scheduleDays"][0]["events"].extend(
                    s["scheduleDays"][0]["events"] * 8
                )
            )
        )


def test_story_gallery_assets_are_validated() -> None:
    payload = base_content()
    payload["story"] = story()
    payload["story"]["galleryAssetIds"] = [ASSET_ID]
    parse(payload)
    payload["story"]["galleryAssetIds"] = [ASSET_ID, ASSET_ID]
    with pytest.raises(ValidationError):
        parse(payload)
    payload["story"]["galleryAssetIds"] = ["https://x.example/a.jpg"]
    with pytest.raises(ValidationError):
        parse(payload)
    payload["story"]["galleryAssetIds"] = [ASSET_ID] * 7
    with pytest.raises(ValidationError):
        parse(payload)


def test_swatches_must_be_hex_colours() -> None:
    payload = base_content()
    payload["dressCode"]["swatches"] = ["red"]
    with pytest.raises(ValidationError):
        parse(payload)


def test_event_category_is_limited() -> None:
    payload = base_content()
    payload["eventCategory"] = "graduation"
    with pytest.raises(ValidationError):
        parse(payload)


def test_primary_date_must_be_iso() -> None:
    payload = base_content()
    payload["primaryDateISO"] = "next saturday"
    with pytest.raises(ValidationError):
        parse(payload)


def test_opening_video_must_be_known() -> None:
    payload = base_content()
    payload["openingVideo"] = {"enabled": True, "videoId": "lavender-tulle"}
    assert parse(payload).opening_video is not None
    payload["openingVideo"] = {"enabled": True, "videoId": "../evil"}
    with pytest.raises(ValidationError):
        parse(payload)
    assert len(ALLOWED_OPENING_VIDEO_IDS) == 18


def test_audio_preset_is_rejected_until_presets_exist() -> None:
    payload = base_content()
    payload["audio"] = {"enabled": True, "trackLabel": "x", "presetId": "anything"}
    with pytest.raises(ValidationError):
        parse(payload)
    payload["audio"] = {"enabled": False, "trackLabel": ""}
    parse(payload)


def test_audio_url_is_not_accepted() -> None:
    payload = base_content()
    payload["audio"] = {
        "enabled": True,
        "trackLabel": "x",
        "audioUrl": "https://x.example/a.mp3",
    }
    with pytest.raises(ValidationError):
        parse(payload)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+91 98200 11223", "919820011223"),
        ("9820011223", "919820011223"),
        ("09820011223", "919820011223"),
        ("+1 (415) 555-0132", "14155550132"),
    ],
)
def test_whatsapp_numbers_are_normalised(raw: str, expected: str) -> None:
    assert normalize_whatsapp_number(raw) == expected


@pytest.mark.parametrize("raw", ["", "abc", "12345", "1" * 16])
def test_bad_whatsapp_numbers_are_rejected(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_whatsapp_number(raw)


def test_blank_whatsapp_number_means_none() -> None:
    payload = base_content()
    payload["rsvp"]["whatsappNumber"] = ""
    assert parse(payload).rsvp.whatsapp_number is None


# --- requests ---------------------------------------------------------------


def test_create_requires_a_known_template_and_language() -> None:
    ok = InvitationCreate.model_validate({"templateId": "wedding-hindu-phere"})
    assert ok.language == "en"
    with pytest.raises(ValidationError):
        InvitationCreate.model_validate({"templateId": "graduation-classic"})
    with pytest.raises(ValidationError):
        InvitationCreate.model_validate(
            {"templateId": "wedding-hindu-phere", "language": "hi"}
        )
    with pytest.raises(ValidationError):
        InvitationCreate.model_validate(
            {"templateId": "wedding-hindu-phere", "status": "published"}
        )


def test_update_is_partial_and_rejects_unknown_fields() -> None:
    update = InvitationUpdate.model_validate({"showGalleryPin": True})
    assert update.show_gallery_pin is True
    assert update.content is None
    for field in ("status", "slug", "expiresAt", "ownerId", "publishedAt"):
        with pytest.raises(ValidationError):
            InvitationUpdate.model_validate({field: "x"})
    with pytest.raises(ValidationError):
        InvitationUpdate.model_validate({"language": "fr"})


def test_slug_request_normalises_and_validates() -> None:
    assert SlugRequest.model_validate({"slug": "  Aarav-Meher "}).slug == "aarav-meher"
    for bad in ("ab", "admin", "-x-", "a--b", "has space"):
        with pytest.raises(ValidationError):
            SlugRequest.model_validate({"slug": bad})


# --- responses --------------------------------------------------------------


def test_public_response_has_no_owner_or_status() -> None:
    fields = set(InvitationPublicResponse.model_fields)
    assert not fields & {"owner_id", "status", "id", "event_id", "published_at"}
    assert "gallery_pin" in fields


def test_owner_response_serialises_in_camel_case() -> None:
    fields = InvitationOwnerResponse.model_fields
    assert "owner_id" not in fields
    assert fields["template_id"].alias == "templateId"
