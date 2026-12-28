"""Request and response models for digital invitations.

``InviteContent`` mirrors the UI's ``InviteData`` (``yaadein-ui/src/assets/templates/core/types.ts``)
but is deliberately stricter:

* Unknown fields are rejected (``extra="forbid"``), so nothing unexpected is stored.
* Every string has a length limit, and every list has a size limit.
* Links must be ``https://``. Plain ``http:``, ``javascript:`` and ``data:`` are rejected.
* Images are never accepted as URLs. The owner uploads a photo through the API and only
  an asset id is stored (``honorees.photoAssetId``). The API resolves it to a URL when it
  returns the invitation. A client-sent ``photoUrl`` is rejected.
* The gallery PIN is never part of the content. Only ``showPin`` (a yes/no) is stored.

Field names are camelCase on the wire, like the other schemas.
"""

import re
import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)
from pydantic.alias_generators import to_camel

from src.core.invitations import (
    ALLOWED_LANGUAGES,
    ALLOWED_TEMPLATE_IDS,
    DEFAULT_LANGUAGE,
    normalize_slug,
    slug_error,
)

# ---------------------------------------------------------------------------
# Limits. Keep the story limits in sync with yaadein-ui .../core/storyLimits.ts.
# ---------------------------------------------------------------------------

LABEL_MAX = 80  # names, tags, times, headings
TEXT_MAX = 300  # descriptions, attire, chapter lines
LONG_TEXT_MAX = 600  # FAQ answers, gift note, venue blurb, invitation message
URL_MAX = 500

MAX_STORY_DAYS = 8
MAX_STORY_EVENTS_PER_DAY = 8
MAX_STORY_HOTELS = 8
MAX_STORY_FAQS = 10
MAX_ITINERARY_ITEMS = 12
MAX_REGISTRY_LINKS = 5
MAX_SWATCHES = 6
MAX_GALLERY_ASSETS = 6

# Opening videos shipped in yaadein-ui/public/assets/templates/opening-videos/
# (registry: core/openingVideos.ts). Must match that registry.
ALLOWED_OPENING_VIDEO_IDS: frozenset[str] = frozenset(
    {
        "lavender-tulle",
        "blush-petals",
        "white-feathers",
        "mother-of-pearl",
        "gold-arch-nikah",
        "crimson-curtain",
        "indian-palace-fireworks",
        "arabian-sunset-veil",
        "bordeaux-lace",
        "starlight-butterfly",
        "fairytale-lavender-waltz",
        "velvet-cloud-reveal",
        "crimson-key-door",
        "burning-heart-gala",
        "gold-tray-love",
        "birthday-lace-envelope",
        "blue-velvet-birthday",
        "princess-ballgown",
    }
)

# Audio presets are supplied later (plan step A4). Until then, the list is empty and
# any ``audio.presetId`` is rejected. A4 fills this in and the UI registry must match.
ALLOWED_AUDIO_PRESET_IDS: frozenset[str] = frozenset()

_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")
_ASSET_ID = re.compile(r"^[0-9a-fA-F-]{36}$")


class BaseSchema(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class ContentModel(BaseSchema):
    """Base for everything inside ``content``: unknown fields are an error."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        extra="forbid",
        str_strip_whitespace=True,
    )


def _clean(value: str) -> str:
    if _CTRL_CHARS.search(value):
        raise ValueError("Text contains control characters.")
    return value


def _https_url(value: str) -> str:
    value = _clean(value)
    if not re.match(r"^https://[^\s<>\"']+$", value, flags=re.IGNORECASE):
        raise ValueError("Use a full link that starts with https://")
    return value


Label = Annotated[str, StringConstraints(max_length=LABEL_MAX)]
Text = Annotated[str, StringConstraints(max_length=TEXT_MAX)]
LongText = Annotated[str, StringConstraints(max_length=LONG_TEXT_MAX)]
HttpsUrl = Annotated[str, StringConstraints(max_length=URL_MAX)]


def normalize_whatsapp_number(value: str) -> str:
    """Return digits only, with the 91 prefix for a bare 10-digit Indian number.

    Raises ``ValueError`` if the result is not a plausible number (11 to 15 digits).
    Mirrors ``buildWhatsAppLink`` in the UI (``core/links.ts``).
    """
    digits = re.sub(r"\D", "", value).lstrip("0")
    full = f"91{digits}" if len(digits) == 10 else digits
    if not 11 <= len(full) <= 15:
        raise ValueError("Enter a valid WhatsApp number with country code.")
    return full


# ---------------------------------------------------------------------------
# Content (mirrors InviteData)
# ---------------------------------------------------------------------------


class ItineraryItem(ContentModel):
    id: Annotated[str, StringConstraints(max_length=40)]
    title: Label
    date: Label
    time: Label
    lunar_or_sub_note: Text | None = None
    venue_name: Label
    address: Text
    meal_or_dress_note: Text | None = None
    map_query: Label | None = None

    _check = field_validator(
        "id",
        "title",
        "date",
        "time",
        "lunar_or_sub_note",
        "venue_name",
        "address",
        "meal_or_dress_note",
        "map_query",
    )(lambda v: _clean(v) if isinstance(v, str) else v)


class RegistryLink(ContentModel):
    label: Label
    url: HttpsUrl

    @field_validator("label")
    @classmethod
    def _label(cls, v: str) -> str:
        return _clean(v)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return _https_url(v)


class Honorees(ContentModel):
    primary_name: Label
    primary_subtext: Text | None = None
    secondary_name: Label | None = None
    secondary_subtext: Text | None = None
    monogram: Annotated[str, StringConstraints(max_length=12)] | None = None
    # The only way to attach a portrait. ``photoUrl`` is not accepted.
    photo_asset_id: str | None = None

    _check = field_validator(
        "primary_name",
        "primary_subtext",
        "secondary_name",
        "secondary_subtext",
        "monogram",
    )(lambda v: _clean(v) if isinstance(v, str) else v)

    @field_validator("photo_asset_id")
    @classmethod
    def _asset(cls, v: str | None) -> str | None:
        if v is not None and not _ASSET_ID.match(v):
            raise ValueError("Invalid photo id.")
        return v


class HotelRecommendation(ContentModel):
    name: Label
    address: Text
    note: Text | None = None

    _check = field_validator("name", "address", "note")(
        lambda v: _clean(v) if isinstance(v, str) else v
    )


class Venue(ContentModel):
    name: Label
    address_line1: Text
    address_line2: Text | None = None
    city: Label
    # Either a search phrase or an https link (``buildMapsLink`` in the UI treats
    # anything else as search text, so plain text is fine here).
    map_query_or_url: Annotated[str, StringConstraints(max_length=URL_MAX)]
    hotel_recommendation: HotelRecommendation | None = None

    _check = field_validator(
        "name", "address_line1", "address_line2", "city", "map_query_or_url"
    )(lambda v: _clean(v) if isinstance(v, str) else v)


class DressCode(ContentModel):
    title: Label
    note: Text | None = None
    swatches: list[str] = Field(default_factory=list, max_length=MAX_SWATCHES)

    _check = field_validator("title", "note")(
        lambda v: _clean(v) if isinstance(v, str) else v
    )

    @field_validator("swatches")
    @classmethod
    def _swatches(cls, v: list[str]) -> list[str]:
        for colour in v:
            if not _HEX_COLOUR.match(colour):
                raise ValueError("Colours must look like #A1B2C3.")
        return v


class Rsvp(ContentModel):
    enabled: bool = True
    deadline_text: Label = ""
    whatsapp_number: str | None = None

    @field_validator("deadline_text")
    @classmethod
    def _deadline(cls, v: str) -> str:
        return _clean(v)

    @field_validator("whatsapp_number")
    @classmethod
    def _number(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return normalize_whatsapp_number(v)


class GalleryLink(ContentModel):
    """The optional link to the owner's own event gallery.

    ``eventSlug`` is not accepted from the client: the API fills it in from the linked
    event (``Invitation.event_id``). Only the wording and the PIN switch are stored.
    The PIN itself is never stored in the content.
    """

    enabled: bool = False
    cta_label: Label = ""
    subtitle: Text = ""
    show_pin: bool = False

    _check = field_validator("cta_label", "subtitle")(lambda v: _clean(v))


class Audio(ContentModel):
    enabled: bool = False
    track_label: Label = ""
    preset_id: str | None = None

    @field_validator("track_label")
    @classmethod
    def _label(cls, v: str) -> str:
        return _clean(v)

    @field_validator("preset_id")
    @classmethod
    def _preset(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if v not in ALLOWED_AUDIO_PRESET_IDS:
            raise ValueError("Unknown music choice.")
        return v


class OpeningVideo(ContentModel):
    enabled: bool = False
    video_id: str | None = None

    @field_validator("video_id")
    @classmethod
    def _video(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if v not in ALLOWED_OPENING_VIDEO_IDS:
            raise ValueError("Unknown opening video.")
        return v


class Closing(ContentModel):
    heading: Label
    note: Text
    signature: Label

    _check = field_validator("heading", "note", "signature")(lambda v: _clean(v))


class StoryEvent(ContentModel):
    time: Label
    title: Label
    description: Text

    _check = field_validator("time", "title", "description")(lambda v: _clean(v))


class StoryDay(ContentModel):
    day: Label
    events: list[StoryEvent] = Field(max_length=MAX_STORY_EVENTS_PER_DAY)

    @field_validator("day")
    @classmethod
    def _day(cls, v: str) -> str:
        return _clean(v)


class StoryHotel(ContentModel):
    name: Label
    tag: Label
    description: Text
    booking_note: Text | None = None

    _check = field_validator("name", "tag", "description", "booking_note")(
        lambda v: _clean(v) if isinstance(v, str) else v
    )


class StoryFaq(ContentModel):
    question: Text
    answer: LongText

    _check = field_validator("question", "answer")(lambda v: _clean(v))


class StoryChapters(ContentModel):
    countdown_eyebrow: Text
    countdown_script: Text
    countdown_quote: Text
    where_script: Text
    venue_blurb: LongText
    gallery_script: Text
    gallery_quote: Text
    schedule_script: Text
    dress_script: Text
    dress_subtitle: Text
    stay_script: Text
    gift_script: Text
    faq_script: Text
    closing_script: Text
    closing_note: Text

    @field_validator("*")
    @classmethod
    def _all(cls, v: str) -> str:
        return _clean(v)


class StoryContent(ContentModel):
    schedule_days: list[StoryDay] = Field(max_length=MAX_STORY_DAYS)
    women_attire: Text
    men_attire: Text
    hotels: list[StoryHotel] = Field(max_length=MAX_STORY_HOTELS)
    faqs: list[StoryFaq] = Field(max_length=MAX_STORY_FAQS)
    gift_note: LongText
    direct_gift_details: Text
    chapters: StoryChapters
    # Cinematic gallery photos, stored as asset ids (resolved to URLs by the API).
    gallery_asset_ids: list[str] = Field(
        default_factory=list, max_length=MAX_GALLERY_ASSETS
    )

    _check = field_validator(
        "women_attire", "men_attire", "gift_note", "direct_gift_details"
    )(lambda v: _clean(v))

    @field_validator("gallery_asset_ids")
    @classmethod
    def _gallery(cls, v: list[str]) -> list[str]:
        for asset_id in v:
            if not _ASSET_ID.match(asset_id):
                raise ValueError("Invalid photo id.")
        if len(set(v)) != len(v):
            raise ValueError("The same photo is listed twice.")
        return v


class InviteContent(ContentModel):
    """The editable, text-only body of an invitation (stored as ``content``)."""

    event_category: Literal["wedding", "birthday"]
    eyebrow: Label
    sacred_verse: Text | None = None
    headline: Label
    subheadline: Text
    hosts_line: Text
    invitation_message: LongText
    honorees: Honorees
    # The UI field is `primaryDateISO` (capital ISO), which `to_camel` would not produce.
    primary_date_iso: Annotated[str, StringConstraints(max_length=40)] = Field(
        alias="primaryDateISO"
    )
    display_date: Label
    display_time: Label
    display_day: Label | None = None
    display_day_number: Annotated[str, StringConstraints(max_length=4)] | None = None
    display_month_year: Label | None = None
    lunar_or_sub_date: Text | None = None
    venue: Venue
    itinerary: list[ItineraryItem] = Field(
        default_factory=list, max_length=MAX_ITINERARY_ITEMS
    )
    dress_code: DressCode | None = None
    registry: list[RegistryLink] = Field(
        default_factory=list, max_length=MAX_REGISTRY_LINKS
    )
    rsvp: Rsvp
    yaadein_gallery: GalleryLink = Field(default_factory=GalleryLink)
    audio: Audio = Field(default_factory=Audio)
    opening_video: OpeningVideo | None = None
    story: StoryContent | None = None
    closing: Closing

    _check = field_validator(
        "eyebrow",
        "sacred_verse",
        "headline",
        "subheadline",
        "hosts_line",
        "invitation_message",
        "primary_date_iso",
        "display_date",
        "display_time",
        "display_day",
        "display_day_number",
        "display_month_year",
        "lunar_or_sub_date",
    )(lambda v: _clean(v) if isinstance(v, str) else v)

    @field_validator("primary_date_iso")
    @classmethod
    def _iso(cls, v: str) -> str:
        try:
            datetime.fromisoformat(v)
        except ValueError as exc:
            raise ValueError("Use a valid date and time.") from exc
        return v


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class InvitationCreate(BaseSchema):
    """Create a draft from a template. Content is filled in by the editor later."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        extra="forbid",
    )

    template_id: str
    language: str = DEFAULT_LANGUAGE
    content: InviteContent | None = None

    @field_validator("template_id")
    @classmethod
    def _template(cls, v: str) -> str:
        if v not in ALLOWED_TEMPLATE_IDS:
            raise ValueError("Unknown template.")
        return v

    @field_validator("language")
    @classmethod
    def _language(cls, v: str) -> str:
        if v not in ALLOWED_LANGUAGES:
            raise ValueError("Unsupported language.")
        return v


class InvitationUpdate(BaseSchema):
    """Partial update. Only the fields that are sent are changed."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        extra="forbid",
    )

    content: InviteContent | None = None
    language: str | None = None
    event_date: date | None = None
    event_id: uuid.UUID | None = None
    show_gallery_pin: bool | None = None

    @field_validator("language")
    @classmethod
    def _language(cls, v: str | None) -> str | None:
        if v is not None and v not in ALLOWED_LANGUAGES:
            raise ValueError("Unsupported language.")
        return v


class SlugRequest(BaseSchema):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        extra="forbid",
    )

    slug: str

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        slug = normalize_slug(v)
        error = slug_error(slug)
        if error:
            raise ValueError(error)
        return slug


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------


class SlugCheckResponse(BaseSchema):
    slug: str
    available: bool
    reason: str | None = None


class InvitationAssetResponse(BaseSchema):
    """One uploaded photo, as returned right after an upload."""

    id: uuid.UUID
    kind: Literal["portrait", "gallery"]
    url: str
    width: int
    height: int


class InvitationAssetUrls(BaseSchema):
    """Resolved public URLs for the images of an invitation."""

    photo_url: str | None = None
    gallery_urls: list[str] = Field(default_factory=list)


class InvitationOwnerResponse(BaseSchema):
    """What the owner sees: everything, including status and payment-related dates."""

    id: uuid.UUID
    template_id: str
    slug: str | None = None
    status: str
    language: str
    event_date: date | None = None
    event_id: uuid.UUID | None = None
    show_gallery_pin: bool = False
    published_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    content: dict[str, object] = Field(default_factory=dict)
    assets: InvitationAssetUrls = Field(default_factory=InvitationAssetUrls)


class InvitationListItem(BaseSchema):
    """A short row for the dashboard list."""

    id: uuid.UUID
    template_id: str
    slug: str | None = None
    status: str
    language: str
    event_date: date | None = None
    published_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime


class InvitationPublicResponse(BaseSchema):
    """What an anonymous visitor of ``/i/<slug>`` gets. No owner id, no status.

    ``gallery_event_slug`` and ``gallery_pin`` are filled in only when the owner linked
    an active event, and ``gallery_pin`` only when ``show_gallery_pin`` is on.
    """

    template_id: str
    slug: str
    language: str
    expires_at: datetime | None = None
    content: dict[str, object]
    assets: InvitationAssetUrls = Field(default_factory=InvitationAssetUrls)
    gallery_event_slug: str | None = None
    gallery_pin: str | None = None
