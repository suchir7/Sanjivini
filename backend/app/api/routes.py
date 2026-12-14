import io
import json
import os
from datetime import date

from fastapi import APIRouter, HTTPException, UploadFile, File, Depends, Query
import asyncio
import mimetypes
import re
import uuid

from app.ai.gemini_service import gemini_service
from app.ai.groq_service import groq_service
from app.core.config import settings
from app.core.supabase import insert_one, table, update_one, upload_bytes
from app.schemas.api import AppointmentCreate, ChatRequest, ChatResponse, FollowUpCreate, PatientCreate, ReferralCreate, ReferralUpdate
from app.schemas.operations import LoginRequest, WorkerCreate, WorkerUpdate, AssignmentCreate, InventoryTransaction, DiagnosticCreate, MedicineCreate
from app.security import current_user, issue_token, require_roles
from app.services.operations import workers, create_worker, update_worker, assignments, assign_patient, assignment_recommendations, inventory, change_inventory, diagnostics, notification_list, mark_notification, audit, audit_list
from app.services.core import (
    create_appointment, create_followup, create_patient, create_referral,
    dashboard_stats, get_facility, get_patient_by_code, nearby_facilities,
    nearby_facility_groups, patient_context, patient_timeline, serialize_patient,
)

router = APIRouter(dependencies=[Depends(current_user)])
auth_router = APIRouter()


def rows(response):
    return response.data or []


def safe_int(value: object, default: int = 0) -> int:
    try: return int(value or default)
    except (TypeError, ValueError): return default


def validate_upload(filename: str, content_type: str | None, data: bytes, allowed: set[str]) -> tuple[str, str]:
    if not data: raise HTTPException(400, "Empty upload")
    ext=os.path.splitext(filename or "")[1].lower()
    mime=(content_type or mimetypes.guess_type(filename or "")[0] or "").lower()
    detected=None
    if data.startswith(b"%PDF-"): detected="application/pdf"
    elif data.startswith(b"\xff\xd8\xff"): detected="image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"): detected="image/png"
    elif data.startswith((b"GIF87a",b"GIF89a")): detected="image/gif"
    if detected and detected not in allowed: raise HTTPException(415,"Unsupported file content")
    if mime and mime not in allowed and mime != "application/octet-stream": raise HTTPException(415,"Unsupported file type")
    if not detected and (mime.startswith("image/") or mime == "application/pdf"):
        raise HTTPException(415,"Could not validate file content")
    if not detected and mime not in allowed: raise HTTPException(415,"Could not validate file type")
    return detected or mime, uuid.uuid4().hex


def facility_view(f: dict, distance: float | None = None) -> dict:
    ownership = str(f.get("ownership_type") or "").upper()
    if ownership not in {"GOVERNMENT", "PRIVATE", "NGO"}:
        hay = f"{f.get('name','')} {f.get('type','')}".upper()
        if any(x in hay for x in ("GOVT", "GOVERNMENT", "PHC", "CHC", "DISTRICT HOSPITAL", "RURAL HOSPITAL", "AREA HOSPITAL", "SUB CENTRE", "SUB-CENTRE")):
            ownership = "GOVERNMENT"
        elif any(x in hay for x in ("PRIVATE", "CLINIC", "NURSING HOME")):
            ownership = "PRIVATE"
        else:
            ownership = "UNKNOWN"
    result = {
        "id": f.get("id"), "facility_code": f.get("facility_code"), "name": f.get("name"),
        "type": f.get("type"), "facility_level": f.get("facility_level") or f.get("type"),
        "ownership_type": ownership, "mandal": f.get("mandal"),
        "village": f.get("village"), "district": f.get("district"), "state": f.get("state"),
        "latitude": f.get("latitude"), "longitude": f.get("longitude"), "contact": f.get("contact", ""),
        "services": f.get("services") or [], "diagnostics": f.get("diagnostics") or [],
        "beds": f.get("beds", 0), "occupied_beds": f.get("occupied_beds", 0),
        "beds_available": f.get("beds_available", max(0, safe_int(f.get("beds")) - safe_int(f.get("occupied_beds")))),
        "staff_count": f.get("staff_count", 0), "emergency_available": f.get("emergency_available", False),
        "status": f.get("status", "UNKNOWN"),
        "source": f.get("source", ""),
        "source_updated_at": f.get("source_updated_at"),
        "data_confidence": f.get("data_confidence"),
        "phone_source": f.get("phone_source"),
        "phone_verified_at": f.get("phone_verified_at"),
        "website": f.get("website"),
        "opening_hours": f.get("opening_hours"),
        "hours_source": f.get("hours_source"),
        "address": f.get("address", ""),
    }
    if distance is not None:
        result["distance_km"] = round(distance, 2)
    return result


@auth_router.post("/auth/login")
def login(data: LoginRequest):
    if not settings.auth_enabled:
        token, expires = issue_token("development", "SUPER_ADMIN", "Development Staff")
        return {"access_token": token, "token_type": "bearer", "expires_in": expires, "auth_enabled": False}
    if settings.dashboard_admin_password == "change-me-in-production" or len(settings.dashboard_admin_password) < 12:
        raise HTTPException(status_code=503, detail="Dashboard admin password is not configured securely")
    if data.email.strip().lower() != settings.dashboard_admin_email.strip().lower() or data.password != settings.dashboard_admin_password:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token, expires = issue_token(data.email.strip().lower(), "SUPER_ADMIN", "PHC Administrator")
    return {"access_token": token, "token_type": "bearer", "expires_in": expires, "auth_enabled": True}

@auth_router.get("/auth/status")
def auth_status():
    return {"auth_enabled": settings.auth_enabled}

@router.get("/health")
async def health():
    try:
        await asyncio.to_thread(lambda: table("facilities").select("id").limit(1).execute())
        supabase_status = "connected"
    except Exception as exc:
        supabase_status = f"error: {type(exc).__name__}"
    return {
        "status": "ok" if supabase_status == "connected" else "degraded",
        "service": "sanjivini-api", "supabase": supabase_status,
        "groq_configured": groq_service.enabled(), "gemini_configured": gemini_service.enabled(),
        "telegram_polling": settings.telegram_mode.lower() == "polling" and bool(settings.telegram_bot_token),
        "whatsapp_kapso_configured": bool(settings.kapso_api_key and settings.kapso_phone_number_id),
    }


@router.get("/dashboard")
def dashboard():
    stats = dashboard_stats()
    try:
        recent = rows(table("alerts").select("*").eq("status", "OPEN").order("created_at", desc=True).limit(8).execute())
    except Exception as exc:
        print(f"Dashboard alerts unavailable: {type(exc).__name__}: {exc}")
        recent = []
    return {"stats": stats, "alerts": recent, "data_status": "partial" if not recent and stats.get("patients", 0) == 0 else "ok"}


@router.get("/patients")
def patients(q: str = "", risk: str | None = None):
    query = table("patients").select("*").order("updated_at", desc=True)
    if q:
        pattern = f"%{q}%"
        query = query.or_(f"name.ilike.{pattern},patient_code.ilike.{pattern},village.ilike.{pattern}")
    if risk:
        query = query.eq("risk_level", risk)
    return [serialize_patient(p) for p in rows(query.execute())]


@router.get("/patients/search")
def patient_search(q: str = "", risk: str | None = None, age_min: int | None = None, age_max: int | None = None, gender: str | None = None, active: bool | None = None, limit: int = 50, offset: int = 0):
    limit=max(1,min(limit,200)); offset=max(0,offset)
    query=table("patients").select("*", count="exact").order("updated_at",desc=True).range(offset,offset+limit-1)
    if q:
        p=f"%{q}%"; query=query.or_(f"name.ilike.{p},patient_code.ilike.{p},phone.ilike.{p},village.ilike.{p}")
    if risk: query=query.eq("risk_level",risk)
    if gender: query=query.eq("gender",gender)
    if active is not None: query=query.eq("active",active)
    if age_min is not None: query=query.gte("age",age_min)
    if age_max is not None: query=query.lte("age",age_max)
    response=query.execute()
    return {"items":[serialize_patient(p) for p in (response.data or [])],"total":response.count or 0,"limit":limit,"offset":offset}


@router.post("/patients", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def add_patient(data: PatientCreate):
    return serialize_patient(create_patient(data))


@router.get("/patients/{patient_code}")
def patient_detail(patient_code: str):
    p = get_patient_by_code(patient_code)
    if not p:
        raise HTTPException(404, "Patient not found")
    reports = rows(table("lab_reports").select("*").eq("patient_id", p["id"]).order("created_at", desc=True).execute())
    messages = rows(table("messages").select("*").eq("patient_id", p["id"]).order("created_at", desc=True).limit(50).execute())
    channel_identities = rows(table("patient_channel_identities").select("channel,external_user_id,phone_number,business_scoped_user_id").eq("patient_id", p["id"]).execute())
    return {
        **serialize_patient(p), "phone": p.get("phone"), "telegram_id": p.get("telegram_id"),
        "channel_identities": channel_identities,
        "latitude": p.get("latitude"), "longitude": p.get("longitude"), "location_accuracy_m": p.get("location_accuracy_m"),
        "conditions": p.get("conditions") or [], "allergies": p.get("allergies") or [], "medications": p.get("medications") or [],
        "timeline": patient_timeline(int(p["id"])),
        "reports": [{"id": r.get("id"), "filename": r.get("filename"), "summary": r.get("ai_summary"), "structured": r.get("structured_results"), "created_at": r.get("created_at")} for r in reports],
        "messages": messages,
    }


@router.get("/referrals")
def referrals(status: str | None = None):
    query = table("referrals").select("*").order("created_at", desc=True)
    if status:
        query = query.eq("status", status)
    out = []
    for r in rows(query.execute()):
        patient_rows = rows(table("patients").select("patient_code,name").eq("id", r.get("patient_id")).limit(1).execute())
        p = patient_rows[0] if patient_rows else None
        out.append({"id": r.get("id"), "referral_code": r.get("referral_code"), "patient": p.get("patient_code") if p else None, "patient_name": p.get("name") if p else None, "reason": r.get("reason"), "required_service": r.get("required_service"), "priority": r.get("priority"), "status": r.get("status"), "created_at": r.get("created_at")})
    return out


@router.post("/referrals", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def add_referral(data: ReferralCreate):
    if not rows(table("patients").select("id").eq("id", data.patient_id).limit(1).execute()):
        raise HTTPException(404, "Patient not found")
    return create_referral(data)


@router.patch("/referrals/{referral_id}", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def update_referral(referral_id: int, data: ReferralUpdate):
    allowed = {"CREATED", "SENT", "ACCEPTED", "APPOINTMENT_SCHEDULED", "PATIENT_VISITED", "TREATMENT_COMPLETED", "FOLLOW_UP", "CLOSED"}
    if data.status not in allowed:
        raise HTTPException(400, "Invalid referral status")
    payload = {"status": data.status}
    if data.notes is not None:
        payload["notes"] = data.notes
    try:
        updated = update_one("referrals", referral_id, payload)
    except RuntimeError:
        raise HTTPException(404, "Referral not found")
    return {"id": updated["id"], "status": updated["status"]}


@router.get("/appointments")
def appointments():
    items = rows(table("appointments").select("*").order("scheduled_at").execute())
    out = []
    for a in items:
        p_rows = rows(table("patients").select("patient_code,name").eq("id", a.get("patient_id")).limit(1).execute())
        p = p_rows[0] if p_rows else {}
        out.append({"id": a.get("id"), "patient": p.get("patient_code"), "patient_name": p.get("name"), "scheduled_at": a.get("scheduled_at"), "type": a.get("appointment_type"), "status": a.get("status")})
    return out


@router.post("/appointments", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def add_appointment(data: AppointmentCreate):
    return create_appointment(data)


@router.get("/followups")
def followups():
    items = rows(table("followups").select("*").order("due_date").execute())
    out = []
    for f in items:
        p_rows = rows(table("patients").select("patient_code,name").eq("id", f.get("patient_id")).limit(1).execute())
        p = p_rows[0] if p_rows else {}
        out.append({"id": f.get("id"), "patient": p.get("patient_code"), "patient_name": p.get("name"), "due_date": f.get("due_date"), "reason": f.get("reason"), "assigned_to": f.get("assigned_to"), "status": f.get("status"), "overdue": f.get("status") == "PENDING" and f.get("due_date", "") < date.today().isoformat()})
    return out


@router.post("/followups", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def add_followup(data: FollowUpCreate):
    return create_followup(data)


@router.get("/facilities")
def facilities():
    return [facility_view(f) for f in rows(table("facilities").select("*").order("type").order("name").execute())]


@router.get("/facilities/{facility_id}")
def facility_detail(facility_id: int):
    f=get_facility(facility_id)
    if not f: raise HTTPException(404,"Facility not found")
    contacts=rows(table("facility_contacts").select("*").eq("facility_id",facility_id).order("verified",desc=True).execute())
    diag=rows(table("diagnostics").select("*").eq("facility_id",facility_id).execute())
    return {**facility_view(f),"contacts":contacts,"diagnostics_records":diag}


@router.get("/facilities/nearby")
def facilities_nearby(latitude: float, longitude: float, required_service: str | None = None, radius_km: float | None = None, emergency: bool = False):
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise HTTPException(400, "Invalid latitude/longitude")
    results = nearby_facilities(latitude, longitude, required_service, None, radius_km or settings.nearby_facility_radius_km, None, emergency)
    return [facility_view(f, d) for d, f in results]


@router.get("/facilities/nearby/grouped")
def facilities_nearby_grouped(latitude: float, longitude: float, required_service: str | None = None, radius_km: float | None = None, emergency: bool = False):
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise HTTPException(400, "Invalid latitude/longitude")
    groups = nearby_facility_groups(latitude, longitude, radius_km or settings.nearby_facility_radius_km, required_service, emergency)
    return {"radius_km": groups["radius_km"], "government": [facility_view(f, d) for d, f in groups["government"]], "private": [facility_view(f, d) for d, f in groups["private"]], "unknown": [facility_view(f, d) for d, f in groups.get("unknown", [])], "all": [facility_view(f, d) for d, f in groups["all"]]}


@router.get("/inventory")
def inventory_api():
    from app.services.operations import inventory as inventory_service
    return [{
        "id":m.get("id"),"facility_id":m.get("facility_id"),"facility":m.get("facility"),
        "name":m.get("name"),"generic_name":m.get("generic_name"),"form":m.get("form"),"strength":m.get("strength"),
        "unit":m.get("unit"),"quantity":int(m.get("quantity") or 0),"minimum_threshold":int(m.get("minimum_threshold") or 0),
        "maximum_quantity":m.get("maximum_quantity"),"batch_number":m.get("batch_number"),"expiry_date":m.get("expiry_date"),
        "supplier":m.get("supplier"),"manufacturer":m.get("manufacturer"),"category":m.get("category") or "MEDICINE",
        "reorder_level":int(m.get("reorder_level") or m.get("minimum_threshold") or 0),"storage_location":m.get("storage_location"),"notes":m.get("notes"),"status":m.get("status")
    } for m in inventory_service()]


@router.post("/inventory/items", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def add_inventory_item(data: MedicineCreate, user=Depends(current_user)):
    if not rows(table("facilities").select("id").eq("id", data.facility_id).limit(1).execute()):
        raise HTTPException(404, "Facility not found")
    payload = data.model_dump(mode="json")
    initial_quantity = int(payload.pop("quantity", 0) or 0)
    item = insert_one("medicines", {**payload, "quantity": initial_quantity})
    if initial_quantity:
        try:
            insert_one("inventory_transactions", {
                "medicine_id": item["id"], "facility_id": item["facility_id"],
                "transaction_type": "INITIAL_STOCK", "quantity_delta": initial_quantity,
                "quantity_after": initial_quantity, "batch_number": item.get("batch_number"),
                "reference": "Initial stock", "actor": user.get("sub", "staff"),
            })
        except Exception as exc:
            print(f"Initial inventory transaction skipped: {type(exc).__name__}: {exc}")
    audit(user, "CREATE", "medicine", item.get("id"), after=item)
    return item


@router.get("/alerts")
def alerts():
    return rows(table("alerts").select("*").order("created_at", desc=True).execute())


@router.post("/patients/{patient_code}/location")
def update_patient_location_api(patient_code: str, latitude: float, longitude: float, accuracy_m: float | None = None):
    p = get_patient_by_code(patient_code)
    if not p:
        raise HTTPException(404, "Patient not found")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise HTTPException(400, "Invalid latitude/longitude")
    groups = nearby_facility_groups(latitude, longitude, settings.nearby_facility_radius_km)
    results = groups["all"]
    payload = {"latitude": latitude, "longitude": longitude, "location_accuracy_m": accuracy_m}
    nearest_gov = groups.get("nearest_government")
    if nearest_gov:
        payload["phc_id"] = nearest_gov[1]["id"]
    elif results:
        payload["phc_id"] = results[0][1]["id"]
    updated = update_one("patients", int(p["id"]), payload)
    if results:
        insert_one("alerts", {"patient_id": updated["id"], "facility_id": results[0][1]["id"], "severity": "INFO", "title": "Patient location received", "message": f"Patient {updated['patient_code']} shared location. {len(results)} operational facilities found within {settings.nearby_facility_radius_km:g} km.", "assigned_role": "ASHA"})
    return {"patient_code": updated["patient_code"], "assigned_government_facility": facility_view(nearest_gov[1], nearest_gov[0]) if nearest_gov else None, "government": [facility_view(f, d) for d, f in groups["government"]], "private": [facility_view(f, d) for d, f in groups["private"]], "unknown": [facility_view(f, d) for d, f in groups.get("unknown", [])], "all": [facility_view(f, d) for d, f in results]}


@router.get("/models")
def models():
    return {
        "providers": {"groq": groq_service.enabled(), "gemini": gemini_service.enabled()},
        "configured_models": {"text": settings.groq_text_model, "reasoning": settings.groq_reasoning_model, "safety": settings.groq_safety_model, "vision": settings.groq_vision_model, "stt": settings.groq_stt_model, "multimodal": settings.gemini_multimodal_model},
        "architecture": {"text": "Groq GPT-OSS 20B with Gemini fallback", "voice": "Groq Whisper Large V3 Turbo with Gemini audio fallback", "image": "Groq Qwen vision with Gemini image fallback", "pdf": "Gemini multimodal with Groq fallback", "safety": "Fast response first; dedicated safety model only for high-risk cases"},
    }


@router.post("/ai/chat", response_model=ChatResponse)
def ai_chat(req: ChatRequest):
    p = get_patient_by_code(req.patient_code)
    if not groq_service.enabled() and not gemini_service.enabled():
        return ChatResponse(reply="AI is not configured yet. Add GROQ_API_KEY or GEMINI_API_KEY to the backend .env and restart Sanjivini.", intent="configuration", risk_level="LOW", patient_code=req.patient_code)
    ctx = patient_context(p)
    lang = req.language if req.language in settings.supported_language_codes else ((p or {}).get("language") if p and (p.get("language") in settings.supported_language_codes) else settings.default_language)
    nearby = []
    if p and p.get("latitude") is not None and p.get("longitude") is not None:
        nearby = [{"name": f["name"], "type": f.get("type"), "ownership_type": f.get("ownership_type"), "facility_level": f.get("facility_level"), "distance_km": round(d, 2), "services": f.get("services") or [], "diagnostics": f.get("diagnostics") or [], "emergency_available": bool(f.get("emergency_available")), "beds_available": f.get("beds_available", 0)} for d, f in nearby_facilities(float(p["latitude"]), float(p["longitude"]), None, None, settings.nearby_facility_radius_km)[:8]]
    history = recent_conversation(int(p["id"]), 10) if p else []
    fast = None
    if groq_service.enabled():
        try:
            fast = groq_service.fast_response(req.message, ctx, lang, nearby, history)
        except Exception as exc:
            print(f"Groq fast-response failed; using Gemini fallback: {type(exc).__name__}: {exc}")
    if not fast:
        if not gemini_service.enabled():
            raise HTTPException(503, "No AI provider is configured")
        fast = {"intent": "unknown", "risk_level": "LOW", "emergency": False, "language": lang, "reply": gemini_service.chat(req.message, ctx, lang, history=history)}
    risk = fast.get("risk_level", "LOW")
    if risk in {"HIGH", "EMERGENCY"} and groq_service.enabled():
        triage = groq_service.triage(req.message, ctx)
        if triage.get("risk_level") in {"HIGH", "EMERGENCY"}:
            fast.update(triage); risk = triage.get("risk_level", risk)
    if p and risk in {"HIGH", "EMERGENCY"}:
        update_one("patients", int(p["id"]), {"risk_level": risk})
        insert_one("alerts", {"patient_id": p["id"], "severity": "EMERGENCY" if risk == "EMERGENCY" else "HIGH", "title": "Potential emergency escalation", "message": fast.get("summary", "Urgent review required"), "assigned_role": "ASHA"})
    reply = fast.get("reply") or "I’m here to help. Could you tell me a little more?"
    if p:
        insert_one("messages", {"patient_id": p["id"], "channel": "WEB", "direction": "INBOUND", "message_type": "TEXT", "content": req.message})
        insert_one("messages", {"patient_id": p["id"], "channel": "WEB", "direction": "OUTBOUND", "message_type": "TEXT", "content": reply})
        insert_one("consultations", {"patient_id": p["id"], "symptoms": req.message, "summary": reply, "risk_level": risk, "source": "WEB"})
    return ChatResponse(reply=reply, intent=fast.get("intent", "unknown"), risk_level=risk, patient_code=p.get("patient_code") if p else req.patient_code, actions=[])


@router.post("/ai/voice")
async def ai_voice(file: UploadFile = File(...), patient_code: str | None = None, language: str = "en"):
    data = await file.read()
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "File too large")
    validate_upload(file.filename or "voice.ogg", file.content_type, data, {"audio/ogg","audio/opus","audio/mpeg","audio/mp4","audio/wav","audio/x-wav","audio/webm","audio/aac"})
    try:
        if groq_service.enabled():
            try:
                transcript = await asyncio.to_thread(groq_service.transcribe, data, "uploaded-voice.ogg", language)
            except Exception:
                if not gemini_service.enabled(): raise
                transcript = await asyncio.to_thread(gemini_service.transcribe_audio, data, file.content_type or "audio/ogg")
        elif gemini_service.enabled():
            transcript = await asyncio.to_thread(gemini_service.transcribe_audio, data, file.content_type or "audio/ogg")
        else:
            raise HTTPException(503, "No AI provider is configured")
        result = ai_chat(ChatRequest(message=transcript, patient_code=patient_code, language=language))
        return {"transcript": transcript, **result.model_dump()}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, f"Could not transcribe audio: {exc}") from exc


@router.post("/ai/document")
async def ai_document(file: UploadFile = File(...), patient_code: str | None = None):
    data = await file.read()
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "File too large")
    filename = os.path.basename(file.filename or "document")[:180]
    ext = os.path.splitext(filename)[1].lower()
    allowed={"application/pdf","image/jpeg","image/png","image/gif","image/webp"}
    mime, upload_id = validate_upload(filename, file.content_type, data, allowed)
    if ext not in {".pdf",".jpg",".jpeg",".png",".gif",".webp"} and mime.startswith("image/"):
        raise HTTPException(415,"Unsupported image extension")
    try:
        structured = None
        if ext == ".pdf" and gemini_service.enabled():
            try:
                structured = await asyncio.to_thread(gemini_service.analyze_document, data, "application/pdf", filename)
            except Exception:
                structured = None
        if structured is None:
            if ext == ".pdf":
                from pypdf import PdfReader
                text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
                if text.strip():
                    raw = await asyncio.to_thread(groq_service._chat, settings.groq_text_model, [{"role": "user", "content": text[:30000]}], temperature=0.1, json_mode=True)
                    structured = json.loads(raw)
                else:
                    import fitz
                    doc = fitz.open(stream=data, filetype="pdf")
                    pages = [page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False).tobytes("jpg") for page in list(doc)[:5]]
                    structured = await asyncio.to_thread(groq_service.analyze_pdf_pages, pages, filename)
            else:
                try:
                    if not gemini_service.enabled():
                        raise RuntimeError("Gemini is not configured")
                    structured = await asyncio.to_thread(gemini_service.analyze_image, data, mime)
                except Exception as gemini_exc:
                    print(f"Gemini web image analysis failed; using Qwen fallback: {type(gemini_exc).__name__}: {gemini_exc}")
                    structured = await asyncio.to_thread(groq_service.extract_lab, data, filename, mime)
    except Exception as exc:
        raise HTTPException(422, f"Could not read this document reliably: {exc}") from exc
    p = get_patient_by_code(patient_code)
    report = None; storage_path = None
    if p:
        try:
            storage_path = upload_bytes(settings.supabase_storage_bucket, f"{p['id']}/{upload_id}-{filename}", data, mime)
        except Exception:
            pass
        summary = structured.get("important_observations") or ["Report extracted for review."]
        report = insert_one("lab_reports", {"patient_id": p["id"], "filename": filename, "structured_results": structured, "ai_summary": json.dumps(summary, ensure_ascii=False), "storage_path": storage_path})
    return {"filename": filename, "structured": structured, "patient_code": patient_code, "stored_report_id": report.get("id") if report else None}


@router.get("/workers")
def list_workers(q: str = "", status: str | None = None):
    return workers(q, status)

@router.post("/workers", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN"))])
def add_worker(data: WorkerCreate, user=Depends(current_user)):
    return create_worker(data.model_dump(), user)

@router.patch("/workers/{worker_id}", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN"))])
def edit_worker(worker_id: int, data: WorkerUpdate, user=Depends(current_user)):
    out=update_worker(worker_id, {k:v for k,v in data.model_dump().items() if v is not None}, user)
    if not out: raise HTTPException(404, "Worker not found")
    return out

@router.get("/assignments")
def list_assignments(patient_id: int | None = None, worker_id: int | None = None, active_only: bool = False):
    return assignments(patient_id, worker_id, active_only)

@router.get("/assignments/recommendations")
def assignment_recommendations_api(patient_id: int, limit: int = 5):
    try: return assignment_recommendations(patient_id, limit)
    except ValueError as exc: raise HTTPException(404, str(exc)) from exc

@router.post("/assignments", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def create_assignment(data: AssignmentCreate, user=Depends(current_user)):
    try: return assign_patient(data.patient_id, data.worker_id, str(user.get("sub")), data.reason, user)
    except ValueError as exc: raise HTTPException(404, str(exc)) from exc

@router.get("/inventory/summary")
def inventory_summary():
    items=inventory()
    return {"total_medicines":len(items),"low_stock":sum(x.get("status")=="LOW_STOCK" for x in items),"out_of_stock":sum(x.get("status")=="OUT_OF_STOCK" for x in items),"expiring_soon":sum(x.get("status")=="EXPIRING_SOON" for x in items),"expired":sum(x.get("status")=="EXPIRED" for x in items),"items":items}

@router.post("/inventory/transactions", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF"))])
def inventory_transaction(data: InventoryTransaction, user=Depends(current_user)):
    try: return change_inventory(data.medicine_id, data.delta, data.transaction_type, str(user.get("sub")), data.reference)
    except ValueError as exc: raise HTTPException(400, str(exc)) from exc

@router.get("/diagnostics")
def list_diagnostics(q: str = ""):
    return diagnostics(q)

@router.post("/diagnostics", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN"))])
def add_diagnostic(data: DiagnosticCreate, user=Depends(current_user)):
    payload=data.model_dump(mode="json")
    out=insert_one("diagnostics", payload); audit(user,"CREATE","diagnostic",out.get("id"),after=out); return out

@router.get("/notifications")
def notifications(status: str | None = None):
    return notification_list(status)

@router.patch("/notifications/{notification_id}", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN", "PHC_STAFF", "ASHA_WORKER"))])
def update_notification(notification_id: int, status: str = Query(..., pattern="^(READ|SENT|DISMISSED|PENDING)$"), user=Depends(current_user)):
    out=mark_notification(notification_id,status,user)
    if not out: raise HTTPException(404,"Notification not found")
    return out

@router.get("/audit-logs", dependencies=[Depends(require_roles("SUPER_ADMIN", "DISTRICT_ADMIN", "PHC_ADMIN"))])
def get_audit_logs(limit: int = 100):
    return audit_list(limit)

@router.get("/search")
def global_search(q: str = Query(..., min_length=1, max_length=120)):
    pattern=f"%{q}%"
    out={"patients":[],"workers":[],"facilities":[],"referrals":[],"appointments":[],"alerts":[]}
    out["patients"]=rows(table("patients").select("id,patient_code,name,phone,village,risk_level").or_(f"name.ilike.{pattern},patient_code.ilike.{pattern},phone.ilike.{pattern},village.ilike.{pattern}").limit(20).execute())
    out["workers"]=rows(table("health_workers").select("id,worker_code,full_name,phone,village,district,status").or_(f"full_name.ilike.{pattern},worker_code.ilike.{pattern},phone.ilike.{pattern},village.ilike.{pattern},district.ilike.{pattern}").limit(20).execute())
    out["facilities"]=rows(table("facilities").select("id,facility_code,name,type,district,state,contact,source,data_confidence").or_(f"name.ilike.{pattern},facility_code.ilike.{pattern},district.ilike.{pattern},state.ilike.{pattern}").limit(20).execute())
    out["referrals"]=rows(table("referrals").select("id,referral_code,reason,status,priority,patient_id").or_(f"referral_code.ilike.{pattern},reason.ilike.{pattern},status.ilike.{pattern},priority.ilike.{pattern}").limit(20).execute())
    out["appointments"]=rows(table("appointments").select("id,appointment_type,status,scheduled_at,patient_id").or_(f"appointment_type.ilike.{pattern},status.ilike.{pattern}").limit(20).execute())
    out["alerts"]=rows(table("alerts").select("id,title,message,severity,status,patient_id").or_(f"title.ilike.{pattern},message.ilike.{pattern},severity.ilike.{pattern},status.ilike.{pattern}").limit(20).execute())
    return out
