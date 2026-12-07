"""Razorpay: create orders, verify checkout and webhook signatures, issue refunds.

Docs: https://razorpay.com/docs/api/orders/ · /payments/refunds/ · /webhooks/validate-test/
"""
import hashlib
import hmac

import httpx

from app.config import get_settings

API = "https://api.razorpay.com/v1"


class RazorpayError(Exception):
    pass


def _auth() -> tuple[str, str]:
    s = get_settings()
    if not s.razorpay_enabled:
        raise RazorpayError("Razorpay is not configured")
    return s.razorpay_key_id, s.razorpay_key_secret


async def _post(path: str, payload: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"{API}{path}", json=payload, auth=_auth())
    except httpx.HTTPError as e:
        raise RazorpayError(f"Razorpay unreachable: {e}") from e
    if r.status_code >= 400:
        raise RazorpayError(f"Razorpay {r.status_code}: {r.text[:300]}")
    return r.json()


async def create_order(amount_rupees: int, receipt: str, notes: dict) -> dict:
    return await _post("/orders", {"amount": amount_rupees * 100, "currency": "INR", "receipt": receipt, "notes": notes})


async def refund(payment_id: str, amount_rupees: int, notes: dict) -> dict:
    return await _post(f"/payments/{payment_id}/refund", {"amount": amount_rupees * 100, "speed": "normal", "notes": notes})


def verify_checkout_signature(order_id: str, payment_id: str, signature: str) -> bool:
    secret = get_settings().razorpay_key_secret
    if not secret:
        return False
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_webhook_signature(body: bytes, signature: str) -> bool:
    secret = get_settings().razorpay_webhook_secret
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
