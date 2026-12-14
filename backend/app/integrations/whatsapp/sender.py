from __future__ import annotations

import asyncio
import httpx

from app.core.config import settings

DEFAULT_BASE = "https://api.kapso.ai/meta/whatsapp"
API_VERSION = "v24.0"


async def send_text(to: str, body: str, phone_number_id: str | None = None, retries: int = 2) -> dict:
    pid = phone_number_id or settings.kapso_phone_number_id
    if not settings.kapso_api_key or not pid:
        raise RuntimeError("Kapso API credentials are not configured")
    url = f"{settings.kapso_base_url.rstrip('/')}/{API_VERSION}/{pid}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"body": body[:4096]},
    }
    headers = {"X-API-Key": settings.kapso_api_key, "Content-Type": "application/json"}
    last = None
    for attempt in range(retries + 1):
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(url, json=payload, headers=headers)
                if r.status_code == 409 and attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r.json()
        except Exception as exc:
            last = exc
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1))
            else:
                raise
    raise last or RuntimeError("Kapso send failed")


async def get_media(media_id: str, phone_number_id: str | None = None) -> tuple[bytes, str]:
    pid = phone_number_id or settings.kapso_phone_number_id
    if not settings.kapso_api_key or not pid:
        raise RuntimeError("Kapso API credentials are not configured")
    meta_url = f"{settings.kapso_base_url.rstrip('/')}/{API_VERSION}/{media_id}"
    headers = {"X-API-Key": settings.kapso_api_key}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(meta_url, headers=headers, params={"phone_number_id": pid})
        r.raise_for_status()
        meta = r.json()
        download_url = meta.get("download_url") or meta.get("url")
        if not download_url:
            raise RuntimeError("Kapso media download URL unavailable")
        d = await client.get(download_url, timeout=60)
        d.raise_for_status()
        return d.content, str(meta.get("mime_type") or "application/octet-stream")

async def send_buttons(to: str, body: str, buttons: list[tuple[str, str]], phone_number_id: str | None = None) -> dict:
    """Send up to three native WhatsApp reply buttons; caller should provide a text fallback."""
    pid = phone_number_id or settings.kapso_phone_number_id
    if not pid or not settings.kapso_api_key: raise RuntimeError("Kapso API credentials are not configured")
    buttons = buttons[:3]
    payload = {"messaging_product":"whatsapp","to":to,"type":"interactive","interactive":{"type":"button","body":{"text":body[:1024]},"action":{"buttons":[{"type":"reply","reply":{"id":bid[:256],"title":title[:20]}} for bid,title in buttons]}}}
    headers={"X-API-Key":settings.kapso_api_key,"Content-Type":"application/json"}
    async with httpx.AsyncClient(timeout=30) as client:
        r=await client.post(f"{settings.kapso_base_url.rstrip('/')}/{API_VERSION}/{pid}/messages",json=payload,headers=headers)
        r.raise_for_status(); return r.json()

async def send_list(to: str, body: str, button_text: str, sections: list[dict], phone_number_id: str | None = None) -> dict:
    pid=phone_number_id or settings.kapso_phone_number_id
    if not pid or not settings.kapso_api_key: raise RuntimeError("Kapso API credentials are not configured")
    payload={"messaging_product":"whatsapp","to":to,"type":"interactive","interactive":{"type":"list","body":{"text":body[:1024]},"action":{"button":button_text[:20],"sections":sections[:10]}}}
    headers={"X-API-Key":settings.kapso_api_key,"Content-Type":"application/json"}
    async with httpx.AsyncClient(timeout=30) as client:
        r=await client.post(f"{settings.kapso_base_url.rstrip('/')}/{API_VERSION}/{pid}/messages",json=payload,headers=headers)
        r.raise_for_status(); return r.json()
