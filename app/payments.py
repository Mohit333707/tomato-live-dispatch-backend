"""Payment webhook verification (HMAC-SHA256, replay and staleness checks).

The provider signs the raw body as: X-Signature: t=<unix seconds>,v1=<hex
HMAC-SHA256(secret, "<t>.<raw body>")>. We verify with hmac.compare_digest,
reject timestamps older than 5 minutes, and reject any webhook id we have
already processed, so a replayed event is never applied twice.
"""
import hashlib
import hmac
import time

from . import config, db


def compute_signature(secret, timestamp, raw_body: bytes):
    msg = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def parse_signature(header):
    """Return (timestamp, v1) or (None, None)."""
    if not header:
        return None, None
    t = None
    v1 = None
    for part in header.split(","):
        part = part.strip()
        if part.startswith("t="):
            t = part[2:]
        elif part.startswith("v1="):
            v1 = part[3:]
    return t, v1


def verify_webhook(raw_body: bytes, signature_header):
    """Returns (ok, error_code, error_message, timestamp)."""
    t, v1 = parse_signature(signature_header)
    if not t or not v1:
        return False, "invalid_signature", "Missing or malformed X-Signature header", None
    try:
        ts = int(t)
    except ValueError:
        return False, "invalid_signature", "Signature timestamp is not a number", None
    if abs(time.time() - ts) > 300:
        return False, "stale_webhook", "Webhook timestamp is older than 5 minutes", ts
    expected = compute_signature(config.WEBHOOK_SECRET, t, raw_body)
    if not hmac.compare_digest(expected, v1):
        return False, "invalid_signature", "Signature does not match, webhook rejected", ts
    return True, None, None, ts


def process_webhook_event(event_id, wtype, order_id, amount):
    """Idempotent processing. Returns (status, message)."""
    if db.webhook_seen(event_id):
        return "duplicate", "Webhook already processed"
    if wtype != "payment.succeeded":
        db.save_webhook(event_id, wtype, order_id, amount)
        return "ignored", f"Webhook type {wtype} ignored"
    order = db.get_order(order_id) if order_id else None
    if not order:
        return "order_not_found", "Order not found for this webhook"
    db.save_webhook(event_id, wtype, order_id, amount)
    if order.get("payment_status") != "paid":
        db.update_order(order_id, payment_status="paid")
    return "processed", "Payment recorded, order is now paid"
