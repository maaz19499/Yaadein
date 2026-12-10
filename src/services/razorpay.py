import hashlib
import hmac
from typing import Any, cast

import httpx

from src.config import settings

RAZORPAY_API_BASE = "https://api.razorpay.com/v1"


class RazorpayNotConfiguredError(RuntimeError):
    pass


class RazorpayApiError(RuntimeError):
    pass


def _sign(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_payment_signature(
    order_id: str, payment_id: str, signature: str
) -> bool:
    """Checkout signature: HMAC-SHA256(order_id|payment_id) with the key secret."""
    secret = settings.RAZORPAY_KEY_SECRET
    if not secret:
        raise RazorpayNotConfiguredError("RAZORPAY_KEY_SECRET is not set.")
    expected = _sign(secret, f"{order_id}|{payment_id}".encode())
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(body: bytes, signature: str) -> bool:
    """Webhook signature: HMAC-SHA256(raw request body) with the webhook secret."""
    secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not secret:
        raise RazorpayNotConfiguredError("RAZORPAY_WEBHOOK_SECRET is not set.")
    return hmac.compare_digest(_sign(secret, body), signature)


async def create_order(
    amount_paise: int, receipt: str, notes: dict[str, str]
) -> dict[str, Any]:
    key_id = settings.RAZORPAY_KEY_ID
    key_secret = settings.RAZORPAY_KEY_SECRET
    if not key_id or not key_secret:
        raise RazorpayNotConfiguredError(
            "RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET are not set."
        )

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{RAZORPAY_API_BASE}/orders",
                auth=(key_id, key_secret),
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "receipt": receipt,
                    "notes": notes,
                },
            )
    except httpx.HTTPError as exc:
        raise RazorpayApiError(f"Razorpay request failed: {exc}") from exc

    if response.status_code != 200:
        raise RazorpayApiError(
            f"Razorpay returned {response.status_code} when creating an order."
        )
    return cast(dict[str, Any], response.json())
