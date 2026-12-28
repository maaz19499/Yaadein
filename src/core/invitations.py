"""Pure rules for digital invitations: slugs, templates, languages and expiry.

No database or HTTP code lives here, so every rule can be unit-tested directly.
The UI mirrors the template ids in ``yaadein-ui/src/assets/templates/registry/metadata.ts``
and the language codes in ``core/types.ts`` (``LanguageCode``).
"""

import re
from datetime import date, datetime, time, timedelta, timezone

# How long an invitation page stays live after the event date.
INVITATION_RETENTION_DAYS = 180
# An unpaid draft that nobody has touched for this long is deleted with its photos.
DRAFT_RETENTION_DAYS = 7

# The event date may be at most this many days after the date of publishing.
INVITATION_MAX_DAYS_AHEAD = 365

# A reservation (slug held by an unpaid invitation) lapses after this long.
SLUG_RESERVATION_MINUTES = 30

# Once an order exists the buyer may be in the payment window or waiting on the
# bank, so the name is held for longer than an ordinary draft hold.
PAYMENT_HOLD_MINUTES = 180

SLUG_MIN_LENGTH = 3
SLUG_MAX_LENGTH = 40

# 3 to 40 chars: lowercase letters, digits and hyphens. No leading or trailing hyphen.
SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$")

# Names that must never be handed out, because they are (or may become) app routes
# or could be used to impersonate the site.
RESERVED_SLUGS: frozenset[str] = frozenset(
    {
        "i",
        "e",
        "admin",
        "api",
        "www",
        "yaadein",
        "login",
        "logout",
        "signup",
        "auth",
        "dashboard",
        "account",
        "settings",
        "billing",
        "pricing",
        "invites",
        "invitation",
        "invitations",
        "templates",
        "template",
        "demo",
        "qrshare",
        "event",
        "events",
        "app",
        "help",
        "support",
        "about",
        "contact",
        "terms",
        "privacy",
        "static",
        "assets",
        "public",
        "null",
        "undefined",
        "root",
        "mail",
        "ftp",
        "blog",
        "status",
    }
)

# Must match LanguageCode in the UI (core/types.ts).
ALLOWED_LANGUAGES: frozenset[str] = frozenset({"en", "kn", "ta", "te", "ml"})
DEFAULT_LANGUAGE = "en"

# Must match the template ids registered in the UI (registry/metadata.ts).
ALLOWED_TEMPLATE_IDS: frozenset[str] = frozenset(
    {
        # Wedding — Cinematic Story + Cultural/Religious Illustrated + Romance Editions
        "wedding-mediterranean-balcony",
        "wedding-azure-sea-vows",
        "wedding-lavender-tulle",
        "wedding-blush-petals",
        "wedding-bordeaux-lace",
        "wedding-white-feathers",
        "wedding-crimson-key-door",
        "wedding-indian-palace-fireworks",
        "wedding-lotus-palace",
        "wedding-gold-arch-nikah",
        "wedding-arabian-sunset-veil",
        "wedding-laylat-al-omr",
        "wedding-mother-of-pearl",
        "wedding-crimson-curtain",
        "wedding-starlight-butterfly",
        "wedding-fairytale-lavender-waltz",
        "wedding-velvet-cloud",
        "wedding-burning-heart-gala",
        "wedding-gold-tray-love",
        "wedding-carmin-vows",
        "wedding-muslim-nikah",
        "wedding-marwari-mehendi",
        "wedding-hindu-phere",
        "wedding-christian-chapel",
        "wedding-jain-heritage",
        "wedding-sikh-anand-karaj",
        "wedding-emerald-jharokha",
        "wedding-burgundy-wax-seal",
        "wedding-udaipur-palace",
        "wedding-vogue-noir",
        "wedding-amalfi-botanical",
        # Birthday — Cinematic Opening Video Editions + Kids Illustrated + Milestone Editions
        "birthday-soiree-palazzo",
        "birthday-blue-velvet-box",
        "birthday-lace-envelope",
        "birthday-princess-ballgown",
        "birthday-swan-lake-soiree",
        "birthday-princess-castle",
        "birthday-superhero-comic",
        "birthday-space-galaxy",
        "birthday-dino-safari",
        "birthday-studio-noir",
        "birthday-pastel-confetti",
        "birthday-champagne-toast",
        "birthday-neon-electric",
        "birthday-sunlit-brunch",
    }
)


def normalize_slug(raw: str) -> str:
    """Trim and lowercase user input. Does not fix invalid characters."""
    return raw.strip().lower()


def slug_error(slug: str) -> str | None:
    """Return a short reason why ``slug`` cannot be used, or None if it is valid.

    ``slug`` should already be normalised with :func:`normalize_slug`.
    """
    if len(slug) < SLUG_MIN_LENGTH:
        return f"Use at least {SLUG_MIN_LENGTH} characters."
    if len(slug) > SLUG_MAX_LENGTH:
        return f"Use at most {SLUG_MAX_LENGTH} characters."
    if not SLUG_PATTERN.match(slug):
        return (
            "Use only lowercase letters, numbers and hyphens, "
            "and do not start or end with a hyphen."
        )
    if "--" in slug:
        return "Do not use two hyphens in a row."
    if slug in RESERVED_SLUGS:
        return "This name is reserved. Please choose another."
    return None


def is_valid_slug(slug: str) -> bool:
    return slug_error(slug) is None


def is_allowed_template(template_id: str) -> bool:
    return template_id in ALLOWED_TEMPLATE_IDS


def is_allowed_language(language: str) -> bool:
    return language in ALLOWED_LANGUAGES


def compute_expires_at(event_date: date) -> datetime:
    """When the page stops being served: the start of the day after day 180.

    The event day counts as day 0, so the page is live for the whole of
    ``event_date + 180 days`` and returns 404 from the next midnight (UTC).
    """
    last_live_day = event_date + timedelta(days=INVITATION_RETENTION_DAYS)
    return datetime.combine(
        last_live_day + timedelta(days=1), time.min, tzinfo=timezone.utc
    )


def is_expired(expires_at: datetime | None, now: datetime) -> bool:
    """True once ``now`` has reached ``expires_at``. A missing value never expires."""
    if expires_at is None:
        return False
    return now >= expires_at


def event_date_error(event_date: date, anchor: datetime) -> str | None:
    """Check the event date against the 1-year cap.

    ``anchor`` is the moment the cap is measured from: ``published_at`` once paid,
    or "now" while the owner is still editing. The date must not be before the
    anchor's date and at most ``INVITATION_MAX_DAYS_AHEAD`` days after it.
    """
    anchor_day = anchor.astimezone(timezone.utc).date()
    if event_date < anchor_day:
        return "The event date cannot be in the past."
    if event_date > anchor_day + timedelta(days=INVITATION_MAX_DAYS_AHEAD):
        return "The event date must be within one year from today."
    return None


def template_category(template_id: str) -> str:
    """The category a template belongs to: the part of its id before the first hyphen."""
    return template_id.split("-", 1)[0]


def payment_hold_reserved_at(now: datetime) -> datetime:
    """The ``slug_reserved_at`` value that holds a slug for ``PAYMENT_HOLD_MINUTES``.

    ``reservation_is_stale`` treats a hold as lapsed ``SLUG_RESERVATION_MINUTES``
    after ``slug_reserved_at``. Moving that timestamp into the future by the
    difference gives a longer hold without a new column.
    """
    return now + timedelta(minutes=PAYMENT_HOLD_MINUTES - SLUG_RESERVATION_MINUTES)


def reservation_is_stale(
    status: str, slug_reserved_at: datetime | None, now: datetime
) -> bool:
    """True if an unpaid invitation's hold on its slug has lapsed.

    Only ``draft`` and ``pending_payment`` invitations hold a slug on a timer. A
    published (or taken-down) invitation keeps its slug. A missing timestamp on an
    unpaid invitation counts as lapsed, so a bad row can never block a name forever.
    """
    if status not in ("draft", "pending_payment"):
        return False
    if slug_reserved_at is None:
        return True
    return now - slug_reserved_at >= timedelta(minutes=SLUG_RESERVATION_MINUTES)
