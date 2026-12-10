import hmac

from fastapi import HTTPException, Request, status

from src.config import settings
from src.models.event import Event
from src.services import rate_limit


async def check_event_pin(request: Request, event: Event, pin: str | None) -> bool:
    """Return True if the event has no PIN or `pin` matches it.

    Every call counts as an attempt per (event, client IP) and is rejected with 429
    once the limit is exceeded; a correct PIN clears the counter. The attempt is
    counted before the comparison so parallel guesses cannot slip past the limit.

    Behind a reverse proxy the client IP is only correct if uvicorn trusts the proxy
    (--proxy-headers with FORWARDED_ALLOW_IPS); otherwise every guest shares one bucket.
    """
    if not event.guest_pin:
        return True

    client_ip = request.client.host if request.client else "unknown"
    key = f"guest_pin:{event.id}:{client_ip}"

    attempts = await rate_limit.hit(key, settings.GUEST_PIN_WINDOW_SECONDS)
    if attempts is not None and attempts > settings.GUEST_PIN_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many PIN attempts. Please try again later.",
            headers={"Retry-After": str(settings.GUEST_PIN_WINDOW_SECONDS)},
        )

    matches = hmac.compare_digest(
        event.guest_pin.strip().encode(), (pin or "").strip().encode()
    )
    if matches:
        await rate_limit.reset(key)
    return matches
