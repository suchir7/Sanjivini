from __future__ import annotations

import hashlib
import hmac
import json

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request

from app.core.config import settings
from app.core.supabase import insert_one, table
from .adapter import handle_event
from .parser import parse_events

router = APIRouter()


def _verify(raw_body: bytes, signature: str | None) -> bool:
    if not settings.kapso_webhook_secret:
        # Development can run without a secret, but production refuses it.
        return settings.environment.lower() not in {"production", "prod"}
    if not signature:
        return False
    sig = signature.strip()
    if sig.startswith("sha256="):
        sig = sig[7:]
    expected = hmac.new(settings.kapso_webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _claim(key: str) -> bool:
    """Claim an event id exactly once. Requires the migration table."""
    try:
        existing = (table("webhook_events").select("id").eq("event_key", key).limit(1).execute()).data or []
        if existing:
            return False
        insert_one("webhook_events", {"event_key": key, "channel": "WHATSAPP"})
        return True
    except Exception as exc:
        # A unique violation from a concurrent webhook means it was already claimed.
        message = str(exc).lower()
        if "duplicate" in message or "unique" in message:
            return False
        raise


@router.post("/webhook/whatsapp")
async def whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
):
    raw = await request.body()
    if not _verify(raw, x_webhook_signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Malformed JSON")

    event_name = request.headers.get("X-Webhook-Event") or body.get("event") or body.get("type")
    if event_name and event_name != "whatsapp.message.received":
        # Acknowledge status/conversation events; Sanjivini only needs inbound messages here.
        return {"status": "ignored", "event": event_name}

    events = parse_events(body)
    if not events:
        return {"status": "ok", "processed": 0}

    accepted = 0
    for event in events:
        key = event.message_id or x_idempotency_key
        if not key:
            # Deterministic fallback for malformed test payloads.
            key = hashlib.sha256(raw).hexdigest()
        if not _claim(key):
            continue
        accepted += 1
        background_tasks.add_task(handle_event, event)

    return {"status": "accepted", "processed": accepted}
