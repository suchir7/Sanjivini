from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class IncomingWhatsApp:
    message_id: str
    phone_number_id: str | None
    external_user_id: str
    phone: str | None
    bsuid: str | None
    parent_bsuid: str | None
    contact_name: str | None
    message_type: str
    text: str | None
    media_id: str | None
    mime_type: str | None
    filename: str | None
    caption: str | None
    latitude: float | None
    longitude: float | None
    timestamp: str | None
    raw: dict[str, Any]


def _items(body: dict[str, Any]) -> list[dict[str, Any]]:
    # v2 Kapso webhook: {event, data:{...}} or buffered {type, batch:true, data:[...]}
    data = body.get("data")
    if body.get("batch") and isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        return [data]
    # Also tolerate direct Kapso/Meta-shaped payloads in tests and migrations.
    return [body] if isinstance(body, dict) else []


def parse_events(body: dict[str, Any]) -> list[IncomingWhatsApp]:
    result: list[IncomingWhatsApp] = []
    for item in _items(body):
        message = item.get("message") or {}
        kapso = message.get("kapso") or {}
        conversation = item.get("conversation") or {}

        # Kapso v2 is Meta-shaped; v1 used message.content/message_type.
        mtype = str(message.get("type") or message.get("message_type") or "").lower()
        if not mtype:
            mtype = "text" if message.get("text") else "unknown"

        phone = message.get("from") or kapso.get("phone_number") or conversation.get("phone_number")
        bsuid = message.get("from_user_id") or kapso.get("business_scoped_user_id")
        parent_bsuid = kapso.get("parent_business_scoped_user_id")
        external = str(bsuid or phone or "")
        if not external:
            continue

        text = (message.get("text") or {}).get("body") if isinstance(message.get("text"), dict) else None
        caption = None
        media_id = None
        mime = None
        filename = None
        lat = lon = None

        if mtype == "image":
            obj = message.get("image") or {}
            media_id = obj.get("id")
            caption = obj.get("caption")
            mime = obj.get("mime_type") or kapso.get("media_data", {}).get("content_type")
        elif mtype == "audio":
            obj = message.get("audio") or {}
            media_id = obj.get("id")
            mime = obj.get("mime_type") or kapso.get("media_data", {}).get("content_type") or "audio/ogg"
        elif mtype == "document":
            obj = message.get("document") or {}
            media_id = obj.get("id")
            filename = obj.get("filename") or kapso.get("media_data", {}).get("filename") or "document"
            caption = obj.get("caption")
            mime = obj.get("mime_type") or kapso.get("media_data", {}).get("content_type")
        elif mtype == "location":
            obj = message.get("location") or {}
            try:
                lat, lon = float(obj.get("latitude")), float(obj.get("longitude"))
            except (TypeError, ValueError):
                lat = lon = None
        elif mtype == "interactive":
            obj = message.get("interactive") or {}
            # Buttons/list replies can be handled as ordinary text.
            br = obj.get("button_reply") or {}
            lr = obj.get("list_reply") or {}
            text = br.get("title") or lr.get("title") or text

        # Kapso's normalized content/transcript is a useful fallback, but never
        # treat arbitrary metadata as patient-authored text.
        if not text and mtype == "text":
            text = kapso.get("content") or message.get("content")

        result.append(IncomingWhatsApp(
            message_id=str(message.get("id") or kapso.get("whatsapp_message_id") or ""),
            phone=str(phone) if phone else None,
            external_user_id=external,
            bsuid=str(bsuid) if bsuid else None,
            parent_bsuid=str(parent_bsuid) if parent_bsuid else None,
            phone_number_id=str(kapso.get("phone_number_id") or item.get("phone_number_id") or conversation.get("phone_number_id") or "") or None,
            contact_name=kapso.get("contact_name") or item.get("contact_name") or conversation.get("contact_name"),
            message_type=mtype.upper(),
            text=(text or "").strip() or None,
            media_id=str(media_id) if media_id else None,
            mime_type=str(mime) if mime else None,
            filename=str(filename) if filename else None,
            caption=str(caption) if caption else None,
            latitude=lat, longitude=lon,
            timestamp=str(message.get("timestamp")) if message.get("timestamp") else None,
            raw=item,
        ))
    return result
