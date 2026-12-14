from __future__ import annotations

import asyncio
import io
import json
import os
import re
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request

from app.ai.gemini_service import gemini_service
from app.ai.groq_service import groq_service
from app.ai.prompts import LAB_PROMPT
from app.core.config import settings
from app.core.supabase import insert_one, update_one, upload_bytes
from app.services.core import (
    create_telegram_patient,
    get_patient_by_telegram,
    nearby_facility_groups,
    nearby_facilities,
    patient_context,
    recent_conversation,
)

telegram_router = APIRouter()
LANGS = {"en": "English", "te": "Telugu", "hi": "Hindi", "ta": "Tamil", "ml": "Malayalam", "mr": "Marathi"}

_polling_task: asyncio.Task | None = None
_stop_event = asyncio.Event()


async def tg_api(method: str, payload: dict | None = None):
    if not settings.telegram_bot_token:
        return None
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}"
    timeout = httpx.Timeout(connect=10.0, read=35.0 if method == "getUpdates" else 60.0, write=30.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload or {})
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(body.get("description", f"Telegram {method} failed"))
        return body


async def tg_send(chat_id: int | str, text: str, reply_markup: dict | None = None):
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    await tg_api("sendMessage", payload)


async def tg_download(file_id: str) -> tuple[bytes, str]:
    meta = await tg_api("getFile", {"file_id": file_id})
    path = (meta.get("result") or {}).get("file_path")
    if not path:
        raise RuntimeError("Telegram file path unavailable")
    url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{path}"
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content, path


def main_keyboard():
    return {
        "keyboard": [
            [{"text": "📍 Share my location", "request_location": True}],
            [{"text": "🏥 Find healthcare facilities"}, {"text": "❓ Ask a health question"}],
            [{"text": "💊 Medicine information"}, {"text": "👤 My profile"}],
            [{"text": "🆘 Emergency help"}, {"text": "ℹ️ Help"}],
        ],
        "resize_keyboard": True,
    }


def location_keyboard():
    return main_keyboard()


def remove_keyboard():
    return {"remove_keyboard": True}


async def notify_asha(text: str):
    chat_ids = [x.strip() for x in settings.asha_telegram_chat_ids.split(",") if x.strip()]
    if not chat_ids:
        return
    await asyncio.gather(*(tg_send(chat_id, text) for chat_id in chat_ids), return_exceptions=True)


def onboarding_gender_keyboard():
    return {
        "keyboard": [
            [{"text": "Female"}, {"text": "Male"}],
            [{"text": "Other"}, {"text": "Prefer not to say"}],
        ],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def onboarding_complete(patient: dict) -> bool:
    try:
        age = int(patient.get("age") or 0)
    except (TypeError, ValueError):
        age = 0
    gender = str(patient.get("gender") or "UNKNOWN").upper()
    return 1 <= age <= 120 and gender != "UNKNOWN"


def _parse_age(text: str) -> int | None:
    cleaned = text.strip().lower()
    match = re.search(r"\b(\d{1,3})\s*(?:years?|yrs?|yo|y/o)?\b", cleaned)
    if not match:
        return None
    age = int(match.group(1))
    return age if 1 <= age <= 120 else None


def _normalize_gender(text: str) -> str | None:
    value = text.strip().lower()
    if value in {"female", "woman", "girl", "f", "👩 female"}:
        return "FEMALE"
    if value in {"male", "man", "boy", "m", "👨 male"}:
        return "MALE"
    if value in {"other", "non-binary", "nonbinary"}:
        return "OTHER"
    if "prefer" in value or "not say" in value:
        return "PREFER_NOT_TO_SAY"
    return None


WELCOME = """🌿 Namaste! I’m Sanjivini.

I’m your AI health-support and care-coordination assistant for symptoms, voice notes, medical reports and finding the right nearby healthcare facility.

You can:
💬 Send a normal message
🎤 Send a Telegram voice note
📷 Send a clear report/prescription photo
📄 Send a PDF medical document
📍 Share your live location
🏥 Find government + private hospitals/clinics near you
👤 View your health profile

🌐 English, Telugu, Hindi, Tamil, Malayalam and Marathi are supported.

⚠️ I’m an AI support assistant, not a doctor. For a serious or life-threatening emergency, seek immediate professional medical care.

Before we start, I need two basic details so I can guide you more safely.

First, how old are you?

You can simply reply with a number, like **24**."""


def save_message(patient_id: int, direction: str, message_type: str, content: str, metadata: dict | None = None):
    return insert_one("messages", {
        "patient_id": patient_id,
        "channel": "TELEGRAM",
        "direction": direction,
        "message_type": message_type,
        "content": content,
        "metadata_json": metadata or {},
    })


def _facility_card(distance: float, facility: dict) -> str:
    beds = max(0, int(facility.get("beds") or 0) - int(facility.get("occupied_beds") or 0))
    services = (facility.get("services") or []) + (facility.get("diagnostics") or [])
    services_text = ", ".join(str(x) for x in services[:4]) or "Services not listed"
    emergency = " • 🚑 Emergency" if facility.get("emergency_available") else ""
    source = " • Geoapify live" if str(facility.get("source", "")).lower() == "geoapify" else " • Official directory" if facility.get("source") else ""
    address = f"\n   📍 {facility.get('address')}" if facility.get("address") else ""
    return (
        f"🏥 {facility.get('name', 'Healthcare facility')}{source}\n"
        f"   {str(facility.get('facility_level') or facility.get('type') or 'FACILITY').replace('_', ' ')} • {distance:.1f} km{emergency}\n"
        f"   📞 {facility.get('contact') or 'Contact unavailable / unverified'}\n"
        f"   🩺 {services_text}\n"
        f"   🛏️ Available beds: {beds}{address}"
    )


def format_location_results(groups: dict[str, Any]) -> str:
    gov = groups.get("government") or []
    private = groups.get("private") or []
    lines = ["📍 I’ve received your location.", "", f"I found {len(groups.get('all') or [])} operational facilities. Private facilities are searched within {groups.get('radius_km', 25):.0f} km; the government network is searched more broadly so the nearest appropriate public hospital in the local district/mandal can be found."]
    if gov:
        lines += ["", "🏛️ GOVERNMENT FACILITIES"]
        lines += [_facility_card(d, f) for d, f in gov[:5]]
    else:
        lines += ["", "🏛️ GOVERNMENT FACILITIES\nNo operational government facility was found in the configured radius."]
    if private:
        lines += ["", "🏥 PRIVATE HOSPITALS / CLINICS"]
        lines += [_facility_card(d, f) for d, f in private[:5]]
    else:
        lines += ["", "🏥 PRIVATE HOSPITALS / CLINICS\nNo operational private facility was found in the configured radius."]
    unknown = groups.get("unknown") or []
    if unknown:
        lines += ["", "🏥 OTHER / OWNERSHIP NOT VERIFIED"]
        lines += [_facility_card(d, f) for d, f in unknown[:3]]
    nearest = groups.get("nearest_government") or groups.get("nearest_private")
    if nearest:
        lines += ["", f"⭐ Recommended starting point\n{_facility_card(nearest[0], nearest[1])}"]
    lines += ["", "Sources: official National Hospital Directory + Geoapify live nearby hospitals/clinics. Geoapify is tried first; the official directory supplements it and becomes the fallback if live discovery returns no usable results. Ownership is shown only when supported by the source. For emergencies, seek immediate professional care."]
    return "\n".join(lines)


async def process_text(patient: dict, text: str) -> str:
    # Shared channel-agnostic Sanjivini core. Telegram remains only the transport.
    from app.services.core import process_patient_text
    return await process_patient_text(patient, text, "TELEGRAM", notify_asha)


async def process_location(patient: dict, chat_id: int, lat: float, lon: float, accuracy: float | None):
    radius_km = float(getattr(settings, "nearby_facility_radius_km", 25.0) or 25.0)
    try:
        groups = await asyncio.to_thread(
            nearby_facility_groups, lat, lon, radius_km, None, False, True
        )
    except Exception as exc:
        print(f"Telegram facility lookup error: {type(exc).__name__}: {exc}")
        groups = {"radius_km": radius_km, "all": [], "government": [], "private": [], "unknown": [], "nearest_government": None, "nearest_private": None}

    # Send the facility result first. Database writes are best-effort and must never block the patient.
    try:
        await tg_send(chat_id, format_location_results(groups), main_keyboard())
    except Exception as exc:
        print(f"Telegram location response error: {type(exc).__name__}: {exc}")

    nearest_gov = groups.get("nearest_government")
    all_results = groups.get("all") or []
    payload = {"latitude": lat, "longitude": lon, "location_accuracy_m": accuracy}
    if nearest_gov and nearest_gov[1].get("id"):
        payload["phc_id"] = nearest_gov[1]["id"]

    # Persist location/alert asynchronously after the response. Temporary Supabase socket errors
    # should not make Telegram report that facility discovery failed.
    try:
        updated = await asyncio.to_thread(update_one, "patients", int(patient["id"]), payload)
        await asyncio.gather(
            asyncio.to_thread(save_message, updated["id"], "INBOUND", "LOCATION", json.dumps({"latitude": lat, "longitude": lon, "accuracy_m": accuracy})),
            asyncio.to_thread(insert_one, "alerts", {
                "patient_id": updated["id"],
                "facility_id": nearest_gov[1].get("id") if nearest_gov else (all_results[0][1].get("id") if all_results and all_results[0][1].get("id") else None),
                "severity": "INFO",
                "title": "Patient shared location",
                "message": f"{updated.get('name', patient.get('name','Patient'))} ({updated.get('patient_code', patient.get('patient_code',''))}) shared location. {len(all_results)} facilities found within {radius_km:g} km.",
                "assigned_role": "ASHA",
            }),
        )
        await notify_asha(
            f"📍 Sanjivini location alert\n\nPatient: {updated.get('name', patient.get('name','Patient'))} ({updated.get('patient_code', patient.get('patient_code',''))})\n"
            f"Facilities found: {len(all_results)} within {radius_km:g} km."
        )
    except Exception as exc:
        print(f"Telegram location persistence skipped: {type(exc).__name__}: {exc}")


async def process_update(update: dict):
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id:
        return

    patient = await asyncio.to_thread(get_patient_by_telegram, str(chat_id))
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        patient = await asyncio.to_thread(create_telegram_patient, chat)
        if onboarding_complete(patient):
            await tg_send(chat_id, "Welcome back 🌿 I remember your basic profile. Tell me what’s bothering you today, or use one of the buttons below.", main_keyboard())
        else:
            await tg_send(chat_id, WELCOME, remove_keyboard())
        return

    if not patient:
        await tg_send(chat_id, "Please send /start first so I can create your Sanjivini health profile.")
        return

    # Complete the two required profile fields before symptom assessment. We still accept a
    # location so the patient is never blocked from emergency facility discovery.
    if not onboarding_complete(patient) and not msg.get("location"):
        try:
            age = int(patient.get("age") or 0)
        except (TypeError, ValueError):
            age = 0
        gender = str(patient.get("gender") or "UNKNOWN").upper()
        if age < 1 or age > 120:
            parsed_age = _parse_age(text) if text else None
            if parsed_age is None:
                await tg_send(chat_id, "Before we talk about your symptoms, what is your age? 🙂\n\nJust send the number, for example: 24", remove_keyboard())
                return
            patient = await asyncio.to_thread(update_one, "patients", int(patient["id"]), {"age": parsed_age})
            await tg_send(chat_id, f"Thanks — {parsed_age}. That helps me guide you more safely.\n\nAnd what is your gender?", onboarding_gender_keyboard())
            return
        if gender == "UNKNOWN":
            parsed_gender = _normalize_gender(text) if text else None
            if parsed_gender is None:
                await tg_send(chat_id, "And what is your gender? You can choose an option below.", onboarding_gender_keyboard())
                return
            patient = await asyncio.to_thread(update_one, "patients", int(patient["id"]), {"gender": parsed_gender})
            await tg_send(chat_id, "Thank you. ❤️ Your basic profile is ready. Now tell me what’s bothering you — what symptom are you experiencing, and when did it start?", main_keyboard())
            return

    # Location is handled before normal text so Telegram's location button is always respected.
    if msg.get("location"):
        loc = msg["location"]
        lat, lon = float(loc["latitude"]), float(loc["longitude"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            await tg_send(chat_id, "I received an invalid location. Please try sharing your location again.", main_keyboard())
            return
        await tg_send(chat_id, "📍 Location received. I’m checking government hospitals, rural/primary facilities and private hospitals/clinics nearby…")
        try:
            await process_location(patient, chat_id, lat, lon, loc.get("horizontal_accuracy"))
        except Exception as exc:
            print(f"Telegram location error: {type(exc).__name__}: {exc}")
            await tg_send(chat_id, "I saved your location, but the facility lookup failed temporarily. Please try the location button again.", main_keyboard())
        return

    if text in {"👤 My profile", "/profile"}:
        context = await asyncio.to_thread(patient_context, patient)
        await tg_send(chat_id, json.dumps(context, ensure_ascii=False, indent=2), main_keyboard())
        return
    if text in {"ℹ️ Help", "/help"}:
        await tg_send(chat_id, "🌿 Send a text or voice note, upload a clear report/prescription image or PDF, or use 📍 Share my location. I can show government and private facilities near you.\n\n⚠️ I’m an AI health-support assistant, not a doctor.", main_keyboard())
        return
    if text == "🆘 Emergency help":
        await tg_send(chat_id, "🆘 If this is an immediate emergency (severe breathing difficulty, severe chest pain, unconsciousness, uncontrolled bleeding, seizure or another life-threatening condition), seek emergency medical care now. Share your location if you need help finding nearby facilities.", main_keyboard())
        return
    if text == "🏥 Find healthcare facilities":
        await tg_send(chat_id, "📍 Please tap “Share my location”. I’ll check the best nearby government and private hospitals/clinics and include a phone number when the live source provides one.", main_keyboard())
        return
    if text == "❓ Ask a health question":
        await tg_send(chat_id, "💬 Ask me anything about health — for example: “What are common symptoms of dengue?”, “How can I prevent diabetes?”, or “What foods are rich in iron?” You don’t need to describe a personal problem.", main_keyboard())
        return
    if text == "💊 Medicine information":
        await tg_send(chat_id, "💊 You can ask about a medicine’s general purpose, common side effects, precautions, or how it is usually used. I won’t replace a clinician or change your prescription.", main_keyboard())
        return

    if msg.get("voice"):
        await tg_send(chat_id, "🎤 Voice message received. ⏳ Transcribing and understanding it…")
        try:
            data, path = await tg_download(msg["voice"]["file_id"])
            # Telegram voice notes are OGG/Opus containers and may be named .oga; Groq accepts OGG, so normalize the upload filename.
            filename = "telegram-voice.ogg"
            try:
                transcript = await asyncio.to_thread(groq_service.transcribe, data, filename, None)
                provider = "groq-whisper"
            except Exception as groq_exc:
                if not gemini_service.enabled():
                    raise groq_exc
                transcript = await asyncio.to_thread(gemini_service.transcribe_audio, data, "audio/ogg")
                provider = "gemini"
            storage_path = None
            try:
                storage_path = await asyncio.to_thread(upload_bytes, settings.supabase_voice_bucket, f"{patient['id']}/{msg['voice']['file_id']}.ogg", data, "audio/ogg")
            except Exception:
                pass
            await asyncio.to_thread(save_message, patient["id"], "INBOUND", "VOICE", transcript, {"telegram_file_id": msg["voice"]["file_id"], "storage_path": storage_path, "transcription_provider": provider})
            reply = await process_text(patient, transcript)
            await tg_send(chat_id, f"🎤 I heard:\n{transcript}\n\n{reply}", main_keyboard())
        except Exception as exc:
            print(f"Telegram voice processing error: {type(exc).__name__}: {exc}")
            await tg_send(chat_id, "I couldn’t process that voice note. Please try again, or send the same message as text.", main_keyboard())
        return

    file_id = None
    file_name = "lab-image.jpg"
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
        file_name = "telegram-photo.jpg"
    elif msg.get("document"):
        file_id = msg["document"].get("file_id")
        file_name = msg["document"].get("file_name") or "document"

    if file_id:
        await tg_send(chat_id, "📄 Document received. ⏳ Reading it now…")
        try:
            data, _ = await tg_download(file_id)
            if len(data) > settings.max_upload_mb * 1024 * 1024:
                raise ValueError(f"File is larger than {settings.max_upload_mb} MB")
            ext = os.path.splitext(file_name)[1].lower()
            if ext == ".pdf":
                mime = "application/pdf"
            elif ext in {".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}:
                mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            else:
                mime = msg.get("document", {}).get("mime_type") or "image/jpeg"
            if ext == ".pdf" and gemini_service.enabled():
                try:
                    structured = await asyncio.to_thread(gemini_service.analyze_document, data, "application/pdf", file_name)
                    provider = "gemini-pdf"
                except Exception:
                    structured = None
                    provider = "fallback"
                if structured is None:
                    from pypdf import PdfReader
                    text_content = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
                    if text_content.strip():
                        raw = await asyncio.to_thread(groq_service._chat, settings.groq_text_model, [{"role": "system", "content": LAB_PROMPT}, {"role": "user", "content": text_content[:30000]}], temperature=0.1, json_mode=True)
                        structured = json.loads(raw)
                    else:
                        import fitz
                        doc = fitz.open(stream=data, filetype="pdf")
                        pages = [page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False).tobytes("jpg") for page in list(doc)[:5]]
                        structured = await asyncio.to_thread(groq_service.analyze_pdf_pages, pages, file_name)
            elif ext == ".pdf":
                from pypdf import PdfReader
                text_content = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
                if text_content.strip():
                    raw = await asyncio.to_thread(groq_service._chat, settings.groq_text_model, [{"role": "system", "content": LAB_PROMPT}, {"role": "user", "content": text_content[:30000]}], temperature=0.1, json_mode=True)
                    try:
                        structured = json.loads(raw)
                    except Exception:
                        structured = {"document_type":"MEDICAL_DOCUMENT","tests":[],"medications":[],"important_observations":[raw],"uncertainty_notes":["Text extraction fallback was used."]}
                    provider = "groq-text"
                else:
                    import fitz
                    doc = fitz.open(stream=data, filetype="pdf")
                    pages = [page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False).tobytes("jpg") for page in list(doc)[:5]]
                    structured = await asyncio.to_thread(groq_service.analyze_pdf_pages, pages, file_name)
                    provider = "groq-qwen-pages"
            else:
                try:
                    # Gemini is the primary multimodal document reader because it handles
                    # OCR/layout more reliably; Qwen remains the fast Groq fallback.
                    if not gemini_service.enabled():
                        raise RuntimeError("Gemini is not configured")
                    structured = await asyncio.to_thread(gemini_service.analyze_image, data, mime)
                    provider = "gemini-vision"
                except Exception as gemini_exc:
                    print(f"Gemini image analysis failed; falling back to Qwen: {type(gemini_exc).__name__}: {gemini_exc}")
                    structured = await asyncio.to_thread(groq_service.extract_lab, data, file_name, mime)
                    provider = "groq-qwen"

            summary = structured.get("important_observations") or []
            storage_path = None
            try:
                storage_path = await asyncio.to_thread(upload_bytes, settings.supabase_storage_bucket, f"{patient['id']}/{file_id}-{file_name}", data, mime)
            except Exception:
                pass
            await asyncio.to_thread(insert_one, "lab_reports", {"patient_id": patient["id"], "filename": file_name, "structured_results": structured, "ai_summary": json.dumps(summary, ensure_ascii=False), "storage_path": storage_path})
            await asyncio.to_thread(save_message, patient["id"], "INBOUND", "DOCUMENT", file_name, {"telegram_file_id": file_id, "storage_path": storage_path, "analysis_provider": provider})
            tests = structured.get("tests") or []
            lines = [f"• {t.get('name')}: {t.get('result')} {t.get('unit','')} ({t.get('flag','UNKNOWN')})" for t in tests[:12] if isinstance(t, dict)]
            reply = "📄 I’ve gone through the document.\n\n" + ("\n".join(lines) if lines else "I couldn’t confidently read specific test values from it.")
            if summary:
                reply += "\n\nWhat I noticed:\n" + "\n".join(f"• {x}" for x in summary[:5])
            reply += "\n\nThis is an AI-assisted reading, not a diagnosis. A qualified healthcare professional should review the report."
            await tg_send(chat_id, reply, main_keyboard())
        except Exception as exc:
            print(f"Telegram document processing error: {type(exc).__name__}: {exc}")
            await tg_send(chat_id, "I couldn’t read this document reliably. Please send a clear image or PDF, preferably under 20 MB.", main_keyboard())
        return

    if text:
        await tg_send(chat_id, "⏳ I’m checking that for you…")
        try:
            reply = await process_text(patient, text)
            await tg_send(chat_id, reply, main_keyboard())
        except Exception as exc:
            print(f"Telegram text processing error: {type(exc).__name__}: {exc}")
            await tg_send(chat_id, "I’m sorry — I couldn’t complete that right now. Please try again in a moment.", main_keyboard())
        return

    await tg_send(chat_id, "I’m here with you. Send a message, voice note, photo/PDF, or use 📍 Share my location.", main_keyboard())


@telegram_router.post("/telegram/webhook")
async def webhook(request: Request):
    if settings.telegram_webhook_secret and request.headers.get("x-telegram-bot-api-secret-token") != settings.telegram_webhook_secret:
        raise HTTPException(403, "Invalid webhook secret")
    await process_update(await request.json())
    return {"ok": True}


async def _handle_update_background(update: dict):
    try:
        await process_update(update)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"Telegram update error: {type(exc).__name__}: {exc}")


async def _poll_loop():
    offset = 0
    try:
        await tg_api("deleteWebhook", {"drop_pending_updates": False})
        me = await tg_api("getMe")
        if me and me.get("result"):
            print(f"Sanjivini Telegram polling active as @{me['result'].get('username', 'bot')}")
        while not _stop_event.is_set():
            try:
                response = await tg_api("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]})
                for update in (response or {}).get("result", []):
                    offset = max(offset, int(update.get("update_id", 0)) + 1)
                    asyncio.create_task(_handle_update_background(update), name=f"telegram-update-{update.get('update_id')}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Telegram polling error: {type(exc).__name__}: {exc}")
                await asyncio.sleep(3)
    except asyncio.CancelledError:
        pass


async def start_polling():
    global _polling_task
    if not settings.telegram_bot_token or settings.telegram_mode.lower() != "polling":
        return
    _stop_event.clear()
    if _polling_task is None or _polling_task.done():
        _polling_task = asyncio.create_task(_poll_loop(), name="sanjivini-telegram-polling")


async def stop_polling():
    global _polling_task
    _stop_event.set()
    if _polling_task and not _polling_task.done():
        _polling_task.cancel()
        try:
            await _polling_task
        except asyncio.CancelledError:
            pass
    _polling_task = None
