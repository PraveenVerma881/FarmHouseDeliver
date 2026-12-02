"""Razorpay server-side order creation and signature verification helpers."""
from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

import httpx


class PaymentProviderError(RuntimeError):
    pass


def razorpay_configured() -> bool:
    return bool(
        os.getenv("RAZORPAY_KEY_ID", "").strip()
        and os.getenv("RAZORPAY_KEY_SECRET", "").strip()
        and os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    )


def razorpay_key_id() -> str:
    return os.getenv("RAZORPAY_KEY_ID", "").strip()


async def create_razorpay_order(amount_paise: int, receipt: str) -> dict[str, Any]:
    if not razorpay_configured():
        raise PaymentProviderError("Online payments are not configured")
    try:
        async with httpx.AsyncClient(timeout=12, auth=(razorpay_key_id(), os.environ["RAZORPAY_KEY_SECRET"])) as client:
            response = await client.post(
                "https://api.razorpay.com/v1/orders",
                json={"amount": amount_paise, "currency": os.getenv("PAYMENT_CURRENCY", "INR"), "receipt": receipt[:40]},
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PaymentProviderError("Could not create an online payment order") from exc
    if not result.get("id") or int(result.get("amount", -1)) != amount_paise:
        raise PaymentProviderError("Payment provider returned an invalid order")
    return result


async def fetch_razorpay_payment(payment_id: str) -> dict[str, Any]:
    if not razorpay_configured():
        raise PaymentProviderError("Online payments are not configured")
    try:
        async with httpx.AsyncClient(timeout=12, auth=(razorpay_key_id(), os.environ["RAZORPAY_KEY_SECRET"])) as client:
            response = await client.get(f"https://api.razorpay.com/v1/payments/{payment_id}")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PaymentProviderError("Could not verify payment with the provider") from exc


def verify_checkout_signature(provider_order_id: str, payment_id: str, signature: str) -> bool:
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").encode()
    digest = hmac.new(secret, f"{provider_order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return bool(secret and hmac.compare_digest(digest, signature))


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").encode()
    digest = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return bool(secret and hmac.compare_digest(digest, signature))
