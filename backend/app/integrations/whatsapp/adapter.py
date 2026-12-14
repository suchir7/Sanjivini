from __future__ import annotations

import asyncio
import io
import json
import os
import re
from typing import Any

from app.ai.gemini_service import gemini_service
from app.ai.groq_service import groq_service
from app.ai.prompts import LAB_PROMPT
from app.core.config import settings
from app.core.supabase import insert_one, update_one, upload_bytes, table
from app.services.core import (
    create_whatsapp_patient, get_patient_by_whatsapp, link_whatsapp_identity,
    patient_context, patient_timeline, get_patient_referrals, get_patient_appointments,
    get_patient_followups, nearby_facility_groups, process_patient_text,
    utc_now,
)
from .parser import IncomingWhatsApp
from .sender import get_media, send_text, send_buttons, send_list


def _parse_age(text: str) -> int | None:
    m = re.search(r"\b(\d{1,3})\b", text.strip())
    if not m:
        return None
    age = int(m.group(1))
    return age if 1 <= age <= 120 else None


def _gender(text: str) -> str | None:
    v = text.strip().lower()
    if v in {"female", "woman", "f", "girl"}: return "FEMALE"
    if v in {"male", "man", "m", "boy"}: return "MALE"
    if v in {"other", "non-binary", "nonbinary"}: return "OTHER"
    if "prefer" in v and "say" in v: return "PREFER_NOT_TO_SAY"
    return None


def _onboarded(p: dict) -> bool:
    try: age = int(p.get("age") or 0)
    except (TypeError, ValueError): age = 0
    return 1 <= age <= 120 and str(p.get("gender") or "UNKNOWN").upper() != "UNKNOWN"


WELCOME = """🌿 Namaste! I’m Sanjivini.

I’m your AI health-support and care-coordination assistant. You can message me normally, send a voice note, share a medical report/photo, or share your location to find nearby healthcare facilities.

Before we begin, may I know your age? 🙂
You can simply reply with a number, like 24."""


async def _menu(patient: dict, to: str, phone_number_id: str | None = None):
    body="How can I help you? You can also type your question naturally."
    try:
        await send_buttons(to, body, [("symptoms","🩺 Symptoms"),("hospital","🏥 Find hospital"),("health","❓ Health question")], phone_number_id)
    except Exception:
        await _send(patient,to,"🩺 Check symptoms\n🏥 Find hospital\n📄 Understand report\n📍 Hospitals near me\n💊 Medicine information\n🧪 Diagnostic services\n🚨 Emergency help\n❓ Health questions",phone_number_id=phone_number_id)




async def _send(patient: dict, to: str, text: str, message_type: str = "TEXT", metadata: dict | None = None,
                phone_number_id: str | None = None, persist: bool = True):
    await send_text(to, text, phone_number_id)
    if not persist:
        return
    try:
        await asyncio.to_thread(insert_one, "messages", {
            "patient_id": patient["id"], "channel": "WHATSAPP", "direction": "OUTBOUND",
            "message_type": message_type, "content": text[:12000], "metadata_json": metadata or {},
        })
    except Exception as exc:
        print(f"WhatsApp outbound persistence warning: {type(exc).__name__}: {exc}")


async def _notify_asha(text: str):
    # The existing prototype notification path is Telegram. WhatsApp alerts still
    # create the same dashboard alert; this optional bridge keeps that path intact.
    try:
        from app.integrations.telegram.bot import notify_asha
        await notify_asha(text)
    except Exception as exc:
        print(f"ASHA notification bridge unavailable: {type(exc).__name__}: {exc}")


def _format_facilities(groups: dict[str, Any]) -> str:
    lines = ["📍 Here are nearby operational healthcare facilities:"]
    gov = groups.get("government") or []
    priv = groups.get("private") or []
    other = groups.get("unknown") or []
    def card(d, f):
        bits = [f"• {f.get('name','Healthcare facility')} — {d:.1f} km",
                f"  {f.get('facility_level') or f.get('type') or 'Healthcare facility'}"]
        if f.get("address"): bits.append(f"  {f['address'][:140]}")
        if f.get("contact") and f.get("contact") != "Not listed": bits.append(f"  ☎ {f['contact']}")
        if f.get("emergency_available"): bits.append("  🚑 Emergency services listed")
        return "\n".join(bits)
    if gov:
        lines += ["", "🏛️ GOVERNMENT"] + [card(d,f) for d,f in gov[:5]]
    if priv:
        lines += ["", "🏥 PRIVATE"] + [card(d,f) for d,f in priv[:5]]
    if other:
        lines += ["", "🏥 OTHER / NOT VERIFIED"] + [card(d,f) for d,f in other[:3]]
    if not gov and not priv and not other:
        lines.append("\nI couldn't find an operational facility in the configured radius.")
    lines.append("\nSources: National Hospital Directory + Geoapify live discovery. Ownership is shown only when supported by the source.")
    return "\n".join(lines)


async def _location(patient: dict, event: IncomingWhatsApp):
    lat, lon = event.latitude, event.longitude
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        await _send(patient, event.phone or event.external_user_id, "I received an invalid location. Please try sharing your location again.", phone_number_id=event.phone_number_id)
        return
    groups = await asyncio.to_thread(nearby_facility_groups, lat, lon, settings.nearby_facility_radius_km)
    results = groups.get("all") or []
    payload = {"latitude": lat, "longitude": lon, "location_accuracy_m": None, "location_updated_at": utc_now()}
    if results:
        gov = groups.get("nearest_government")
        payload["phc_id"] = (gov or results[0])[1].get("id")
    updated = await asyncio.to_thread(update_one, "patients", int(patient["id"]), payload)
    await asyncio.to_thread(insert_one, "messages", {
        "patient_id": updated["id"], "channel": "WHATSAPP", "direction": "INBOUND",
        "message_type": "LOCATION", "content": json.dumps({"latitude": lat, "longitude": lon}),
        "metadata_json": {"phone_number_id": event.phone_number_id}, "external_message_id": event.message_id, "external_user_id": event.external_user_id,
    })
    await _send(updated, event.phone or event.external_user_id, _format_facilities(groups), "LOCATION", phone_number_id=event.phone_number_id)


async def _voice(patient: dict, event: IncomingWhatsApp):
    if not event.media_id:
        raise RuntimeError("Voice media id missing")
    data, mime = await get_media(event.media_id, event.phone_number_id)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"File is larger than {settings.max_upload_mb} MB")
    transcript = ""
    provider = ""
    try:
        transcript = await asyncio.to_thread(groq_service.transcribe, data, "whatsapp-voice.ogg", None)
        provider = "groq-whisper"
    except Exception:
        if not gemini_service.enabled(): raise
        transcript = await asyncio.to_thread(gemini_service.transcribe_audio, data, mime)
        provider = "gemini"
    if not transcript.strip():
        raise ValueError("Empty transcription")
    storage_path = None
    try:
        storage_path = await asyncio.to_thread(upload_bytes, settings.supabase_voice_bucket, f"{patient['id']}/{event.message_id}.ogg", data, mime or "audio/ogg")
    except Exception as exc:
        print(f"WhatsApp voice storage warning: {type(exc).__name__}: {exc}")
    await asyncio.to_thread(insert_one, "messages", {
        "patient_id": patient["id"], "channel": "WHATSAPP", "direction": "INBOUND",
        "message_type": "VOICE", "content": transcript,
        "metadata_json": {"media_id": event.media_id, "storage_path": storage_path, "transcription_provider": provider}, "external_message_id": event.message_id, "external_user_id": event.external_user_id,
    })
    reply = await process_patient_text(patient, transcript, "WHATSAPP", _notify_asha, persist_messages=False)
    await _send(patient, event.phone or event.external_user_id, f"🎤 I heard:\n{transcript}\n\n{reply}", "VOICE", phone_number_id=event.phone_number_id, persist=False)


async def _document(patient: dict, event: IncomingWhatsApp):
    if not event.media_id:
        raise RuntimeError("Media id missing")
    data, provider_mime = await get_media(event.media_id, event.phone_number_id)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"File is larger than {settings.max_upload_mb} MB")
    filename = event.filename or ("whatsapp-image.jpg" if event.message_type == "IMAGE" else "document")
    mime = event.mime_type or provider_mime or "application/octet-stream"
    ext = os.path.splitext(filename)[1].lower()
    if event.message_type == "IMAGE":
        ext = ext or ".jpg"; mime = mime if mime.startswith("image/") else "image/jpeg"
    structured = None
    provider = "unknown"
    if ext == ".pdf" or mime == "application/pdf":
        if gemini_service.enabled():
            try:
                structured = await asyncio.to_thread(gemini_service.analyze_document, data, "application/pdf", filename)
                provider = "gemini-pdf"
            except Exception as exc:
                print(f"Gemini PDF analysis failed: {type(exc).__name__}: {exc}")
        if structured is None:
            from pypdf import PdfReader
            text_content = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
            if text_content.strip() and groq_service.enabled():
                raw = await asyncio.to_thread(groq_service._chat, settings.groq_text_model,
                    [{"role":"system","content":LAB_PROMPT},{"role":"user","content":text_content[:30000]}],
                    temperature=0.1, json_mode=True)
                try: structured=json.loads(raw)
                except Exception: structured={"document_type":"MEDICAL_DOCUMENT","tests":[],"medications":[],"important_observations":[raw],"uncertainty_notes":["Text extraction fallback was used."]}
                provider="groq-text"
            else:
                import fitz
                doc=fitz.open(stream=data,filetype="pdf")
                pages=[page.get_pixmap(matrix=fitz.Matrix(1.6,1.6),alpha=False).tobytes("jpg") for page in list(doc)[:5]]
                structured=await asyncio.to_thread(groq_service.analyze_pdf_pages,pages,filename)
                provider="groq-qwen-pages"
    else:
        try:
            if not gemini_service.enabled(): raise RuntimeError("Gemini not configured")
            structured=await asyncio.to_thread(gemini_service.analyze_image,data,mime)
            provider="gemini-vision"
        except Exception as exc:
            print(f"Gemini image analysis failed; Qwen fallback: {type(exc).__name__}: {exc}")
            structured=await asyncio.to_thread(groq_service.extract_lab,data,filename,mime)
            provider="groq-qwen"
    summary=structured.get("important_observations") or []
    storage_path=None
    try:
        storage_path=await asyncio.to_thread(upload_bytes,settings.supabase_storage_bucket,f"{patient['id']}/{event.message_id}-{filename}",data,mime)
    except Exception as exc:
        print(f"WhatsApp document storage warning: {type(exc).__name__}: {exc}")
    await asyncio.to_thread(insert_one,"lab_reports",{
        "patient_id":patient["id"],"filename":filename,"structured_results":structured,
        "ai_summary":json.dumps(summary,ensure_ascii=False),"storage_path":storage_path
    })
    await asyncio.to_thread(insert_one,"messages",{
        "patient_id":patient["id"],"channel":"WHATSAPP","direction":"INBOUND",
        "message_type":event.message_type,"content":event.caption or filename,
        "metadata_json":{"media_id":event.media_id,"storage_path":storage_path,"analysis_provider":provider}, "external_message_id": event.message_id, "external_user_id": event.external_user_id
    })
    tests=structured.get("tests") or []
    lines=[f"• {t.get('name')}: {t.get('result')} {t.get('unit','')} ({t.get('flag','UNKNOWN')})" for t in tests[:12] if isinstance(t,dict)]
    reply="📄 I’ve gone through the document.\n\n"+("\n".join(lines) if lines else "I couldn’t confidently read specific test values from it.")
    if summary: reply+="\n\nWhat I noticed:\n"+"\n".join(f"• {x}" for x in summary[:5])
    reply+="\n\nThis is an AI-assisted reading, not a diagnosis. A qualified healthcare professional should review the report."
    await _send(patient,event.phone or event.external_user_id,reply,event.message_type,phone_number_id=event.phone_number_id,persist=False)


async def handle_event(event: IncomingWhatsApp):
    if not event.phone:
        return
    patient = await asyncio.to_thread(get_patient_by_whatsapp, event.external_user_id, event.phone, event.bsuid)
    if not patient:
        patient = await asyncio.to_thread(create_whatsapp_patient, event.external_user_id, event.phone, event.contact_name, event.bsuid, settings.default_language)
    else:
        await asyncio.to_thread(link_whatsapp_identity, int(patient["id"]), event.external_user_id, event.phone, event.bsuid)

    # Onboarding first; media/location are allowed through so emergencies/facility lookup are not blocked.
    text = event.text or event.caption or ""
    if text.lower() in {"hi","hello","hey","start","/start"} and not _onboarded(patient):
        await _send(patient,event.phone,WELCOME,phone_number_id=event.phone_number_id); return

    if not _onboarded(patient) and event.message_type == "TEXT":
        try: age=int(patient.get("age") or 0)
        except (TypeError,ValueError): age=0
        if age < 1 or age > 120:
            parsed=_parse_age(text)
            if parsed is None:
                await _send(patient,event.phone,"Before we continue, may I know your age? 🙂\n\nJust send a number, for example: 24",phone_number_id=event.phone_number_id)
                return
            patient=await asyncio.to_thread(update_one,"patients",int(patient["id"]),{"age":parsed})
            await _send(patient,event.phone,f"Thanks — {parsed}. 😊\n\nAnd what is your gender?",phone_number_id=event.phone_number_id); return
        if str(patient.get("gender") or "UNKNOWN").upper()=="UNKNOWN":
            g=_gender(text)
            if not g:
                await _send(patient,event.phone,"And what is your gender? You can reply Female, Male, Other, or Prefer not to say.",phone_number_id=event.phone_number_id); return
            patient=await asyncio.to_thread(update_one,"patients",int(patient["id"]),{"gender":g})
            await _send(patient,event.phone,"Thank you ❤️ Your basic profile is ready.",phone_number_id=event.phone_number_id); await _menu(patient,event.phone,event.phone_number_id); return

    if event.message_type == "LOCATION":
        await _location(patient,event); return
    if event.message_type == "AUDIO":
        await _send(patient,event.phone,"🎤 Voice note received. I’m transcribing it now…",phone_number_id=event.phone_number_id)
        await _voice(patient,event); return
    if event.message_type in {"IMAGE","DOCUMENT"}:
        await _send(patient,event.phone,"📄 I received your file. I’m reading it now…",phone_number_id=event.phone_number_id)
        await _document(patient,event); return

    low=text.lower().strip()
    if low in {"symptoms","check symptoms","🩺 symptoms"}:
        await _send(patient,event.phone,"Tell me what symptoms you are having, when they started, and anything that is worrying you.",phone_number_id=event.phone_number_id); return
    if low in {"hospital","find hospital","🏥 find hospital"}:
        await _send(patient,event.phone,"📍 Share your location and I’ll search live hospitals/clinics first, enrich the leading results with available contact details, and supplement them with our verified directory.",phone_number_id=event.phone_number_id); return
    if low in {"health","health question","❓ health question"}:
        await _send(patient,event.phone,"💬 Ask me anything about health — prevention, nutrition, common conditions, medicines, tests, or general health information. You don’t need to describe a personal problem.",phone_number_id=event.phone_number_id); return
    if low in {"report","understand report","📄 report"}:
        await _send(patient,event.phone,"Please upload a clear medical report, prescription, discharge summary, or PDF.",phone_number_id=event.phone_number_id); return
    if low in {"help","/help","ℹ️ help"}:
        await _send(patient,event.phone,"🌿 You can send text or voice notes, share a medical image/PDF, or share your location. You can also ask naturally about your profile, referrals, appointments or follow-ups.\n\n⚠️ I’m an AI health-support assistant, not a doctor.",phone_number_id=event.phone_number_id); return
    if low in {"my profile","/profile"}:
        await _send(patient,event.phone,json.dumps(await asyncio.to_thread(patient_context,patient),ensure_ascii=False,indent=2),phone_number_id=event.phone_number_id); return
    if low in {"my history","history","/history"}:
        timeline=await asyncio.to_thread(patient_timeline,int(patient["id"]))
        msg="📋 Your recent care history:\n\n"+("\n".join(f"• {x.get('date','')}: {x.get('title')} — {x.get('description','')}" for x in timeline[:10]) if timeline else "No history has been recorded yet.")
        await _send(patient,event.phone,msg,phone_number_id=event.phone_number_id); return
    if low in {"my referral","my referrals","/referral"}:
        rows=await asyncio.to_thread(get_patient_referrals,int(patient["id"]))
        msg="📌 Your referrals:\n\n"+("\n".join(f"• {r.get('referral_code')}: {r.get('reason')} — {r.get('status')}" for r in rows) if rows else "I don’t see any referrals in your record.")
        await _send(patient,event.phone,msg,phone_number_id=event.phone_number_id); return
    if low in {"my appointment","my appointments","/appointment"}:
        rows=await asyncio.to_thread(get_patient_appointments,int(patient["id"]))
        msg="📅 Your appointments:\n\n"+("\n".join(f"• {r.get('scheduled_at')}: {r.get('appointment_type')} — {r.get('status','SCHEDULED')}" for r in rows) if rows else "I don’t see any appointments in your record.")
        await _send(patient,event.phone,msg,phone_number_id=event.phone_number_id); return
    if low in {"my follow-up","my followup","my follow-ups","/followup"}:
        rows=await asyncio.to_thread(get_patient_followups,int(patient["id"]))
        msg="🔔 Your follow-ups:\n\n"+("\n".join(f"• {r.get('due_date')}: {r.get('reason')} — {r.get('status')}" for r in rows) if rows else "I don’t see any follow-ups in your record.")
        await _send(patient,event.phone,msg,phone_number_id=event.phone_number_id); return
    if "nearest government hospital" in low or low in {"nearby hospitals","find healthcare facilities","hospitals near me"}:
        await _send(patient,event.phone,"📍 Please share your WhatsApp location and I’ll check nearby government and private hospitals/clinics.",phone_number_id=event.phone_number_id); return
    if low in {"emergency","emergency help","/emergency"}:
        await _send(patient,event.phone,"🆘 If this is an immediate emergency such as severe breathing difficulty, severe chest pain, unconsciousness, uncontrolled bleeding or seizure, seek emergency medical care now. Share your location if you need help finding a nearby facility.",phone_number_id=event.phone_number_id); return
    if not text:
        await _send(patient,event.phone,"I can help with symptoms, voice notes, medical reports, nearby facilities, referrals and follow-ups. Tell me what you need.",phone_number_id=event.phone_number_id); return

    await _send(patient,event.phone,"⏳ I’m checking that for you…",phone_number_id=event.phone_number_id)
    reply=await process_patient_text(patient,text,"WHATSAPP",_notify_asha,True,event.message_id,event.external_user_id)
    # process_patient_text persists the final response; only send it here.
    await _send(patient,event.phone,reply,phone_number_id=event.phone_number_id, persist=False)
