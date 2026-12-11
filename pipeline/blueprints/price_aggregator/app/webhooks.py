"""Signed webhook intake.

Providers push a full price snapshot for their store, and later an order status
event. Signatures are HMAC-SHA256 over ``"<unix timestamp>.<raw body>"``, sent as
``X-Signature: sha256=<hex>`` with the timestamp in ``X-Timestamp``. The timestamp
is inside the signed material and must be inside a small window, which is what
makes a captured request useless to a replay.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any


class WebhookError(Exception):
    """A rejected webhook, carrying the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def sign(secret: str, body: bytes, timestamp: str | int) -> str:
    """Hex digest a provider (or a test) uses to sign a payload."""
    material = f"{timestamp}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()


def verify(
    secret: str,
    body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    tolerance_seconds: int,
    now: float | None = None,
) -> None:
    if not secret:
        raise WebhookError(500, "provider has no webhook secret configured")
    if not signature_header or not timestamp_header:
        raise WebhookError(401, "X-Signature and X-Timestamp headers are required")
    try:
        timestamp = int(timestamp_header)
    except (TypeError, ValueError) as exc:
        raise WebhookError(401, "X-Timestamp must be a unix timestamp") from exc
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_seconds:
        raise WebhookError(401, "webhook timestamp outside the allowed window (possible replay)")
    provided = signature_header.split("=", 1)[1] if signature_header.startswith("sha256=") else signature_header
    expected = sign(secret, body, timestamp)
    if not hmac.compare_digest(provided.strip().lower(), expected):
        raise WebhookError(401, "invalid webhook signature")


def parse_price_snapshot(payload: Any) -> list[dict[str, Any]]:
    """Validate a price snapshot into normalised offers."""
    if not isinstance(payload, dict):
        raise WebhookError(400, "body must be a JSON object")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise WebhookError(400, "items must be a non-empty list")
    offers: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise WebhookError(400, "every item must be an object")
        sku = str(raw.get("sku") or "").strip()
        name = str(raw.get("name") or "").strip()
        price = raw.get("price_cents")
        if not sku or not name:
            raise WebhookError(400, "every item needs a sku and a name")
        if isinstance(price, bool) or not isinstance(price, int) or price < 0:
            raise WebhookError(400, "price_cents must be a non-negative integer")
        offers.append(
            {"sku": sku, "name": name, "price_cents": price, "in_stock": bool(raw.get("in_stock", True))}
        )
    return offers


def parse_order_event(payload: Any) -> tuple[str, str, int | None]:
    """Validate an order status event into ``(order_id, status, eta_minutes)``."""
    if not isinstance(payload, dict):
        raise WebhookError(400, "body must be a JSON object")
    order_id = str(payload.get("order_id") or "").strip()
    status = str(payload.get("status") or "").strip().upper()
    if not order_id:
        raise WebhookError(400, "order_id is required")
    if status not in {"PLACED", "CONFIRMED", "PACKED", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"}:
        raise WebhookError(400, "status is not a recognised order state")
    eta = payload.get("eta_minutes")
    if eta is not None and (isinstance(eta, bool) or not isinstance(eta, int) or eta < 0):
        raise WebhookError(400, "eta_minutes must be a non-negative integer")
    return order_id, status, eta
