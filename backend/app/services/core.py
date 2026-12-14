from __future__ import annotations

from datetime import date, datetime, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Any

from app.core.config import settings
from app.core.supabase import insert_one, table, update_one, rpc
from app.schemas.api import AppointmentCreate, FollowUpCreate, PatientCreate, ReferralCreate
from app.services.facility_discovery import discover_nearby, persist_discovered, reverse_admin


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _rows(response) -> list[dict]:
    return response.data or []


def _safe_insert_alert(patient: dict, risk: str, summary: str, emergency: bool = False) -> dict | None:
    """Create at most one equivalent open escalation in a short window."""
    try:
        existing = _rows(table("alerts").select("*").eq("patient_id", patient["id"]).eq("status", "OPEN").order("created_at", desc=True).limit(5).execute())
        title = "AI triage escalation"
        for a in existing:
            if a.get("title") == title and a.get("severity") in {"HIGH", "EMERGENCY"}:
                return a
        return insert_one("alerts", {
            "patient_id": patient["id"],
            "severity": "EMERGENCY" if emergency or risk == "EMERGENCY" else "HIGH",
            "title": title, "message": summary or "Clinical review required",
            "assigned_role": "ASHA",
        })
    except Exception as exc:
        print(f"Alert creation failed: {type(exc).__name__}: {exc}")
        return None


def get_patient_by_code(code: str | None) -> dict | None:
    if not code:
        return None
    rows = _rows(table("patients").select("*").eq("patient_code", code).limit(1).execute())
    return rows[0] if rows else None


def get_patient_by_telegram(telegram_id: str) -> dict | None:
    rows = _rows(table("patients").select("*").eq("telegram_id", str(telegram_id)).limit(1).execute())
    return rows[0] if rows else None


def get_patient_by_whatsapp(external_user_id: str, phone: str | None = None, bsuid: str | None = None) -> dict | None:
    """Resolve a WhatsApp identity to the existing Sanjivini patient."""
    candidates = [x for x in (external_user_id, bsuid, phone) if x]
    for value in candidates:
        rows = _rows(
            table("patient_channel_identities")
            .select("patient_id")
            .eq("channel", "WHATSAPP")
            .eq("external_user_id", str(value))
            .limit(1)
            .execute()
        )
        if rows:
            patient_rows = _rows(table("patients").select("*").eq("id", rows[0]["patient_id"]).limit(1).execute())
            if patient_rows:
                return patient_rows[0]
    # Backward/upgrade compatibility: phone can match the existing patient.phone.
    if phone:
        rows = _rows(table("patients").select("*").eq("phone", str(phone)).limit(1).execute())
        if rows:
            return rows[0]
    return None


def create_whatsapp_patient(external_user_id: str, phone: str | None = None,
                            name: str | None = None, bsuid: str | None = None,
                            language: str = "en") -> dict:
    existing = get_patient_by_whatsapp(external_user_id, phone, bsuid)
    if existing:
        return existing
    payload = {
        "patient_code": f"P-WA-{str(external_user_id)[-24:]}",
        "name": (name or "WhatsApp Patient")[:180],
        "age": 0,
        "gender": "UNKNOWN",
        "language": language,
        "phone": phone or None,
        "village": "Unknown",
    }
    patient = insert_one("patients", payload)
    identities = [str(external_user_id)]
    if phone and str(phone) not in identities:
        identities.append(str(phone))
    if bsuid and str(bsuid) not in identities:
        identities.append(str(bsuid))
    for identity in identities:
        try:
            insert_one("patient_channel_identities", {
                "patient_id": patient["id"], "channel": "WHATSAPP",
                "external_user_id": identity,
                "phone_number": phone,
                "business_scoped_user_id": bsuid,
            })
        except Exception as exc:
            # A concurrent webhook may have created the identity; resolve it again.
            print(f"WhatsApp identity insert warning: {type(exc).__name__}: {exc}")
    return patient


def link_whatsapp_identity(patient_id: int, external_user_id: str, phone: str | None = None,
                           bsuid: str | None = None) -> None:
    try:
        rows = _rows(
            table("patient_channel_identities")
            .select("id")
            .eq("channel", "WHATSAPP")
            .eq("external_user_id", str(external_user_id))
            .limit(1)
            .execute()
        )
        payload = {"patient_id": patient_id, "phone_number": phone, "business_scoped_user_id": bsuid}
        if rows:
            table("patient_channel_identities").update(payload).eq("id", rows[0]["id"]).execute()
        else:
            insert_one("patient_channel_identities", {
                **payload, "channel": "WHATSAPP", "external_user_id": str(external_user_id)
            })
    except Exception as exc:
        print(f"WhatsApp identity linking warning: {type(exc).__name__}: {exc}")


def get_patient_referrals(patient_id: int) -> list[dict]:
    return _rows(table("referrals").select("*").eq("patient_id", patient_id).order("created_at", desc=True).limit(10).execute())


def get_patient_appointments(patient_id: int) -> list[dict]:
    return _rows(table("appointments").select("*").eq("patient_id", patient_id).order("scheduled_at", desc=False).limit(10).execute())


def get_patient_followups(patient_id: int) -> list[dict]:
    return _rows(table("followups").select("*").eq("patient_id", patient_id).order("due_date", desc=False).limit(10).execute())


def facility_grounded_response(patient: dict, text: str) -> str | None:
    """Return a grounded facility answer using live web-backed discovery first.

    The local Supabase facility cache is retained as a fallback, but generic
    requests such as “top hospitals in Guntur” never rely on the cached list alone.
    Contact numbers are emitted only when supplied by the live provider or a
    trusted stored record; the model is never allowed to invent them.
    """
    import re
    from app.services.facility_discovery import discover_live_city_facilities, discover_geoapify
    lower=text.lower().strip()
    facility_words=("hospital","phc","clinic","health centre","health center","facility","doctor","diagnostic","x-ray","xray","ultrasound","blood test","maternity","emergency care")
    if not any(w in lower for w in facility_words): return None

    # Explicit “top/best hospitals in <place>” queries are live-search requests.
    # Extract only the location phrase; do not send the whole natural-language
    # question to geocoding because words such as “top 10” reduce accuracy.
    city_match=re.search(r"\b(?:in|near|around|at)\s+([a-z0-9 .,'-]{2,80}?)(?:\?|$|\b(?:please|right now|today)\b)", lower)
    city_query=None
    if city_match:
        candidate=city_match.group(1).strip(" ,.-")
        candidate=re.sub(r"\b(top|best|good|nearest|nearby)\s+", "", candidate).strip()
        if candidate and len(candidate.split()) <= 8:
            city_query=candidate
    requested=10 if re.search(r"\btop\s*(10|ten)\b|\b10\s+(?:best|top)\b", lower) else 5
    ranking_query=any(w in lower for w in ("top","best","good","recommended","popular","nearest"))

    if city_query and any(w in lower for w in ("hospital","clinic","health centre","health center")):
        try:
            from app.services.facility_discovery import discover_live_city_facilities
            location, live=discover_live_city_facilities(city_query, requested)
            if live:
                lines=[f"🌐 Live healthcare search for {location.get('formatted') or city_query}:",
                       "These are live provider results, ranked by hospital type, available contact/details and location—not a medical quality guarantee."]
                for i,f in enumerate(live[:requested],1):
                    phone=f.get("contact") or "Phone unavailable / unverified"
                    if str(phone).lower() in {"not listed","not available","unknown"}: phone="Phone unavailable / unverified"
                    lines.append(f"\n{i}. 🏥 {f.get('name')}"
                                 f"\n📍 {f.get('address') or 'Address unavailable'}"
                                 f"\n📞 {phone}"
                                 f"\n📏 {f.get('distance_km','—')} km from {location.get('city') or city_query}"
                                 f"\n🔗 {f.get('website') or 'Website not listed'}"
                                 f"\n📌 Live source: Geoapify")
                return "".join(lines)
        except Exception as exc:
            print(f"Live city facility search failed: {type(exc).__name__}: {exc}")

    contact_request=any(w in lower for w in ("phone","number","contact","call"))
    # Contact lookup by explicit facility name is safer than letting an LLM invent it.
    if contact_request:
        quoted=re.sub(r"[^a-z0-9 ]+"," ",lower).strip()
        terms=[t for t in quoted.split() if len(t)>2 and t not in {"give","phone","number","contact","tell","what","the","of","hospital","please"}]
        if terms:
            try:
                pattern="%"+"%".join(terms[:5])+"%"
                matches=_rows(table("facilities").select("*").ilike("name", pattern).limit(5).execute())
                if matches:
                    lines=[]
                    for f in matches:
                        phone=f.get("contact")
                        if phone and str(phone).lower() not in {"not listed","not available","unknown"}:
                            lines.append(f"🏥 {f.get('name')}\n📍 {f.get('address') or f.get('district') or 'Address unavailable'}\n📞 {phone}\n📌 Source: {f.get('phone_source') or f.get('source') or 'facility directory'}")
                        else:
                            lines.append(f"🏥 {f.get('name')}\n📞 Phone: unavailable / unverified\n📌 Source: {f.get('source') or 'facility directory'}")
                    return "\n\n".join(lines)
            except Exception as exc: print(f"Facility contact lookup failed: {type(exc).__name__}: {exc}")
    lat,lon=patient.get("latitude"),patient.get("longitude")
    if lat is None or lon is None:
        phc=get_facility(patient.get("phc_id"))
        if phc: lat,lon=phc.get("latitude"),phc.get("longitude")
    if lat is None or lon is None: return "Please share your location so I can find real nearby healthcare facilities."
    service=None
    for candidate in ("x-ray","ultrasound","blood test","maternity","cardiology","orthopedics","cancer"):
        if candidate in lower: service=candidate; break
    emergency=any(w in lower for w in ("emergency","unconscious","severe breathing","severe chest pain"))
    try:
        # For conversational hospital discovery, query the live provider first.
        live=discover_geoapify(float(lat),float(lon),settings.nearby_facility_radius_km)
        if live:
            from app.services.core import haversine_km as _hk
            ranked=[]
            for f in live:
                try: d=_hk(float(lat),float(lon),float(f["latitude"]),float(f["longitude"]))
                except Exception: d=9999.0
                ranked.append((d,f))
            ranked.sort(key=lambda x:(x[0], 0 if str(x[1].get("type")).upper()=="HOSPITAL" else 1))
            items=ranked[:10]
            lines=["🌐 Live healthcare results near you:","Contact details below come from the live provider when available; unavailable numbers are not guessed."]
            for d,f in items:
                phone=f.get("contact") or "phone unavailable / unverified"
                lines.append(f"\n🏥 {f.get('name')} • {d:.1f} km\n📍 {f.get('address') or f.get('district') or 'Address unavailable'}\n📞 {phone}\n🔗 {f.get('website') or 'Website not listed'}\n📌 Source: Geoapify live")
            return "".join(lines)

        groups=nearby_facility_groups(float(lat),float(lon),settings.nearby_facility_radius_km,service,emergency,True)
        items=groups.get("all") or []
        if not items: return "I couldn't find an operational facility in the configured search radius from the available data."
        lines=["Here are the most relevant operational facilities from the available data:"]
        for d,f in items[:5]:
            phone=f.get("contact")
            phone_text=phone if phone and str(phone).lower() not in {"not listed","not available","unknown"} else "phone unavailable / unverified"
            lines.append(f"\n🏥 {f.get('name')} • {d:.1f} km\n📍 {f.get('address') or f.get('district') or 'Address unavailable'}\n📞 {phone_text}\n🩺 {', '.join((f.get('services') or [])[:3]) or 'Services not listed'}\n📌 Source: {f.get('source') or 'facility directory'}")
        return "".join(lines)
    except Exception as exc:
        print(f"Grounded facility lookup failed: {type(exc).__name__}: {exc}")
        return "I couldn't access the facility network right now. Please try again shortly or share your location again."


async def process_patient_text(patient: dict, text: str, source: str,
                               notify: Any | None = None, persist_messages: bool = True,
                               external_message_id: str | None = None, external_user_id: str | None = None) -> str:
    """Channel-agnostic Sanjivini text/triage pipeline used by Telegram and WhatsApp."""
    import asyncio
    from app.ai.gemini_service import gemini_service
    from app.ai.groq_service import groq_service

    ctx = await asyncio.to_thread(patient_context, patient)
    history = await asyncio.to_thread(recent_conversation, int(patient["id"]), 10)
    nearby = []
    if patient.get("latitude") is not None and patient.get("longitude") is not None:
        groups = await asyncio.to_thread(
            nearby_facility_groups, float(patient["latitude"]), float(patient["longitude"]),
            settings.nearby_facility_radius_km, None, False, False
        )
        nearby = [{
            "name": f["name"], "type": f.get("type"), "facility_level": f.get("facility_level"),
            "ownership_type": f.get("ownership_type"), "distance_km": round(d, 2),
            "contact": f.get("contact", ""), "services": f.get("services") or [],
            "diagnostics": f.get("diagnostics") or [],
            "emergency_available": bool(f.get("emergency_available")),
            "beds_available": f.get("beds_available", 0),
        } for d, f in (groups.get("all") or [])[:10]]

    supported = settings.supported_language_codes
    language = patient.get("language", "en") if patient.get("language", "en") in supported else settings.default_language
    fast = None
    if groq_service.enabled():
        try:
            fast = await asyncio.to_thread(groq_service.fast_response, text, ctx, language, nearby, history)
        except Exception as exc:
            print(f"Groq fast-response failed; using Gemini fallback: {type(exc).__name__}: {exc}")
    if not fast:
        if not gemini_service.enabled():
            raise RuntimeError("No AI provider is configured")
        raw_reply = await asyncio.to_thread(gemini_service.chat, text, ctx, language, history)
        fast = {"intent": "unknown", "risk_level": "LOW", "emergency": False, "language": language, "summary": "", "reply": raw_reply}

    risk = fast.get("risk_level", "LOW")
    if risk in {"HIGH", "EMERGENCY"} and groq_service.enabled():
        triage = await asyncio.to_thread(groq_service.triage, text, ctx)
        if triage.get("risk_level") in {"HIGH", "EMERGENCY"}:
            fast.update(triage)
            risk = triage.get("risk_level", risk)

    detected = fast.get("language")
    if detected in supported:
        language = detected
        patient = await asyncio.to_thread(update_one, "patients", int(patient["id"]), {"language": detected})

    if risk in {"HIGH", "EMERGENCY"}:
        previous_risk = patient.get("risk_level", "LOW")
        await asyncio.to_thread(update_one, "patients", int(patient["id"]), {"risk_level": risk})
        if previous_risk != risk:
            try:
                await asyncio.to_thread(insert_one, "risk_events", {"patient_id": patient["id"], "previous_risk": previous_risk, "new_risk": risk, "reason": fast.get("summary") or "AI risk assessment", "source": source})
            except Exception as exc:
                print(f"Risk event logging skipped: {type(exc).__name__}: {exc}")
        alert = await asyncio.to_thread(_safe_insert_alert, patient, risk, fast.get("summary") or "Clinical review required", bool(fast.get("emergency")))
        if notify and alert:
            try:
                await notify(
                    f"🚨 Sanjivini escalation\n\nPatient: {patient.get('name')} ({patient.get('patient_code')})\n"
                    f"Risk: {risk}\n{alert.get('message', 'Clinical review required')}\n\n"
                    "Please review the patient in the Sanjivini dashboard."
                )
            except Exception as exc:
                print(f"Escalation notification failed: {type(exc).__name__}: {exc}")

    grounded = None
    if fast.get("intent") in {"facility", "location", "diagnostic_search", "diagnostic"} or any(w in text.lower() for w in ("best hospital", "hospital near", "hospital phone", "phone number", "x-ray", "xray", "ultrasound", "blood test", "clinic near")):
        grounded = await asyncio.to_thread(facility_grounded_response, patient, text)
    reply = grounded or fast.get("reply") or "I’m here to help. Could you tell me a little more?"
    tasks = [asyncio.to_thread(insert_one, "consultations", {
        "patient_id": patient["id"], "symptoms": text, "summary": reply,
        "risk_level": risk, "source": source,
    })]
    if persist_messages:
        tasks.extend([
            asyncio.to_thread(insert_one, "messages", {
                "patient_id": patient["id"], "channel": source, "direction": "INBOUND",
                "message_type": "TEXT", "content": text,
                "external_message_id": external_message_id, "external_user_id": external_user_id,
            }),
            asyncio.to_thread(insert_one, "messages", {
                "patient_id": patient["id"], "channel": source, "direction": "OUTBOUND",
                "message_type": "TEXT", "content": reply,
            }),
        ])
    await asyncio.gather(*tasks)
    return reply


def get_facility(facility_id: int | None) -> dict | None:
    if facility_id is None:
        return None
    rows = _rows(table("facilities").select("*").eq("id", facility_id).limit(1).execute())
    return rows[0] if rows else None


def patient_context(patient: dict | None) -> dict | None:
    if not patient:
        return None
    phc = get_facility(patient.get("phc_id"))
    return {
        "patient_code": patient.get("patient_code"),
        "name": patient.get("name"),
        "age": patient.get("age"),
        "gender": patient.get("gender"),
        "language": patient.get("language", "en"),
        "village": patient.get("village"),
        "location": {
            "latitude": patient.get("latitude"),
            "longitude": patient.get("longitude"),
            "accuracy_m": patient.get("location_accuracy_m"),
        },
        "risk_level": patient.get("risk_level", "LOW"),
        "conditions": patient.get("conditions") or [],
        "allergies": patient.get("allergies") or [],
        "medications": patient.get("medications") or [],
        "phc": phc.get("name") if phc else None,
    }


def recent_conversation(patient_id: int, limit: int = 10) -> list[dict[str, str]]:
    rows = _rows(
        table("messages")
        .select("direction,message_type,content,created_at")
        .eq("patient_id", patient_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    rows.reverse()
    return [
        {"role": "user" if r.get("direction") == "INBOUND" else "assistant",
         "type": r.get("message_type", "TEXT"), "content": str(r.get("content") or "")[:1600]}
        for r in rows
    ]


def create_patient(data: PatientCreate, telegram_id: str | None = None, name: str | None = None) -> dict:
    payload = data.model_dump()
    if telegram_id is not None:
        payload["telegram_id"] = str(telegram_id)
    if name is not None:
        payload["name"] = name
    payload["patient_code"] = f"P-{datetime.now(timezone.utc).strftime('%y%m%d%H%M%S%f')[-12:]}"
    return insert_one("patients", payload)


def create_telegram_patient(chat: dict, language: str = "en") -> dict:
    existing = get_patient_by_telegram(str(chat.get("id")))
    if existing:
        return existing
    payload = {
        "patient_code": f"P-TG-{chat.get('id')}",
        "name": chat.get("first_name") or "Telegram Patient",
        "age": 0,
        "gender": "UNKNOWN",
        "language": language,
        "telegram_id": str(chat.get("id")),
        "village": "Unknown",
    }
    return insert_one("patients", payload)


def create_referral(data: ReferralCreate) -> dict:
    payload = data.model_dump()
    payload["referral_code"] = f"R-{datetime.now(timezone.utc).strftime('%y%m%d%H%M%S%f')[-12:]}"
    return insert_one("referrals", payload)


def create_appointment(data: AppointmentCreate) -> dict:
    return insert_one("appointments", data.model_dump(mode="json"))


def create_followup(data: FollowUpCreate) -> dict:
    return insert_one("followups", data.model_dump(mode="json"))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def _facility_ownership(facility: dict) -> str:
    value = str(facility.get("ownership_type") or "").upper().strip()
    if value in {"GOVERNMENT", "PRIVATE", "NGO"}:
        return value
    haystack = f"{facility.get('name','')} {facility.get('type','')}".upper()
    if any(x in haystack for x in ("GOVT", "GOVERNMENT", "PHC", "CHC", "DISTRICT HOSPITAL", "RURAL HOSPITAL", "AREA HOSPITAL", "SUB CENTRE", "SUB-CENTRE")):
        return "GOVERNMENT"
    if any(x in haystack for x in ("PRIVATE", "CLINIC", "NURSING HOME")):
        return "PRIVATE"
    return "UNKNOWN"


def _facility_level(facility: dict) -> str:
    value = str(facility.get("facility_level") or facility.get("type") or "FACILITY").upper().replace(" ", "_")
    return value


def _service_match(facility: dict, required_service: str | None) -> bool:
    if not required_service:
        return True
    service = required_service.lower().strip()
    values = (facility.get("services") or []) + (facility.get("diagnostics") or [])
    return any(service in str(item).lower() for item in values)


def _facility_score(facility: dict, distance: float, required_service: str | None = None, emergency: bool = False) -> float:
    score = distance
    if required_service and _service_match(facility, required_service):
        score -= 4.0
    if emergency and facility.get("emergency_available"):
        score -= 12.0
    if int(facility.get("beds") or 0) > int(facility.get("occupied_beds") or 0):
        score -= 1.0
    return score


def _nearby_from_db(latitude: float, longitude: float, radius_km: float, ownership_type: str | None = None) -> list[tuple[float, dict]]:
    """Fast spatial lookup in Postgres; compatibility fallback for older schemas."""
    try:
        response = rpc("nearby_facilities_geo", {
            "p_lat": latitude, "p_lon": longitude, "p_radius_km": radius_km, "p_ownership": ownership_type, "p_limit": 200
        })
        rows = _rows(response)
    except Exception as exc:
        print(f"Spatial RPC unavailable; using compatibility lookup: {type(exc).__name__}: {exc}")
        try:
            rows = _rows(table("facilities").select("*").eq("status", "OPERATIONAL").limit(50000).execute())
        except Exception as exc2:
            print(f"Facility database lookup unavailable: {type(exc2).__name__}: {exc2}")
            return []
    ranked=[]
    for facility in rows:
        ownership = _facility_ownership(facility)
        if ownership_type and ownership != ownership_type.upper(): continue
        try: distance=float(facility.get("distance_km")) if facility.get("distance_km") is not None else haversine_km(latitude,longitude,float(facility["latitude"]),float(facility["longitude"]))
        except (KeyError,TypeError,ValueError): continue
        if distance<=radius_km:
            enriched=dict(facility); enriched.pop("distance_km",None); enriched["ownership_type"]=ownership; enriched["facility_level"]=_facility_level(facility)
            enriched["beds_available"]=max(0,int(facility.get("beds") or 0)-int(facility.get("occupied_beds") or 0))
            enriched["ranking_score"]=round(_facility_score(facility,distance),3); ranked.append((distance,enriched))
    return sorted(ranked,key=lambda x:(x[1].get("ranking_score",x[0]),x[0]))

def nearby_facilities(latitude: float, longitude: float, required_service: str | None = None,
                      facility_type: str | None = None, radius_km: float = 25.0,
                      ownership_type: str | None = None, emergency: bool = False) -> list[tuple[float, dict]]:
    rows = _nearby_from_db(latitude, longitude, radius_km, ownership_type)
    out = []
    for distance, facility in rows:
        if facility_type and str(facility.get("type", "")).upper() != facility_type.upper():
            continue
        if required_service and not _service_match(facility, required_service):
            continue
        facility["ranking_score"] = round(_facility_score(facility, distance, required_service, emergency), 3)
        out.append((distance, facility))
    return sorted(out, key=lambda x: (x[1].get("ranking_score", x[0]), x[0]))


def _norm_name(value: Any) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _merge_facilities(primary: list[tuple[float, dict]], extra: list[tuple[float, dict]]) -> list[tuple[float, dict]]:
    """Merge CSV-backed and Geoapify results, suppressing name/coordinate duplicates."""
    merged = list(primary)
    for distance, item in extra:
        name_key = _norm_name(item.get("name"))
        duplicate = False
        for d0, existing in merged:
            if abs(float(item.get("latitude", 999)) - float(existing.get("latitude", -999))) < 0.0008 and abs(float(item.get("longitude", 999)) - float(existing.get("longitude", -999))) < 0.0008:
                duplicate = True; break
            if name_key and name_key == _norm_name(existing.get("name")) and abs(distance - d0) < 0.8:
                duplicate = True; break
        if not duplicate:
            merged.append((distance, item))
    return sorted(merged, key=lambda x: (x[1].get("ranking_score", x[0]), x[0]))


def nearby_facility_groups(latitude: float, longitude: float, radius_km: float = 25.0,
                           required_service: str | None = None, emergency: bool = False,
                           live_discovery: bool = True) -> dict[str, Any]:
    """Build a resilient facility list from Geoapify + the official directory.

    Strategy:
      1. Try Geoapify first for live nearby hospitals/clinics.
      2. Always supplement successful Geoapify results with official-directory
         facilities, especially government/PHC/CHC facilities.
      3. If Geoapify returns nothing or fails, the official directory becomes
         the complete fallback so location search still works.
      4. Merge and deduplicate by coordinates/name, then rank by distance.
    """
    gov_radius = max(
        radius_km,
        float(getattr(settings, "government_facility_radius_km", 50.0) or 50.0),
    )

    live_ranked: list[tuple[float, dict]] = []
    geo_ok = False

    # Primary live lookup: Geoapify is attempted before the official-directory lookup.
    if live_discovery and settings.geoapify_api_key:
        live = discover_nearby(latitude, longitude, radius_km)
        for facility in live:
            try:
                distance = haversine_km(
                    latitude,
                    longitude,
                    float(facility["latitude"]),
                    float(facility["longitude"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if distance <= radius_km:
                facility["ranking_score"] = round(
                    _facility_score(facility, distance, required_service, emergency), 3
                )
                live_ranked.append((distance, facility))
        geo_ok = bool(live_ranked)
        print(f"Facility discovery: Geoapify={'OK' if geo_ok else 'EMPTY/FAILED'} ({len(live_ranked)} usable)")

    # Official directory lookup. This is intentionally performed even when Geoapify
    # succeeds so the final answer is combined, not provider-exclusive.
    local = nearby_facilities(
        latitude, longitude, required_service, None, radius_km, None, emergency
    )
    government = nearby_facilities(
        latitude, longitude, required_service, None, gov_radius, "GOVERNMENT", emergency
    )

    official: list[tuple[float, dict]] = list(local)
    existing_codes = {str(f.get("facility_code")) for _, f in official}
    for distance, facility in government:
        if str(facility.get("facility_code")) not in existing_codes:
            official.append((distance, facility))

    if not geo_ok:
        print("Facility discovery: using official directory as fallback for Geoapify")

    combined = _merge_facilities(official, live_ranked)

    # Cache Geoapify results only after the patient-facing result has been assembled.
    if live_ranked:
        try:
            persist_discovered([f for _, f in live_ranked])
        except Exception as exc:
            print(f"Live facility cache skipped: {type(exc).__name__}: {exc}")

    government_out = [(d, f) for d, f in combined if _facility_ownership(f) == "GOVERNMENT"]
    private_out = [(d, f) for d, f in combined if _facility_ownership(f) == "PRIVATE"]
    unknown_out = [(d, f) for d, f in combined if _facility_ownership(f) == "UNKNOWN"]

    government_out.sort(key=lambda x: (x[1].get("ranking_score", x[0]), x[0]))
    private_out.sort(key=lambda x: (x[1].get("ranking_score", x[0]), x[0]))
    unknown_out.sort(key=lambda x: x[0])
    combined.sort(key=lambda x: (x[1].get("ranking_score", x[0]), x[0]))

    return {
        "radius_km": radius_km,
        "all": combined,
        "government": government_out,
        "private": private_out,
        "unknown": unknown_out,
        "geoapify_used": bool(live_discovery and settings.geoapify_api_key),
        "geoapify_found": len(live_ranked),
        "official_found": len(official),
        "nearest_government": government_out[0] if government_out else None,
        "nearest_private": private_out[0] if private_out else None,
    }

def nearest_facilities(required_service: str | None = None) -> list[dict]:
    rows = _rows(table("facilities").select("*").eq("status", "OPERATIONAL").execute())
    if required_service:
        service = required_service.lower()
        filtered = [
            f for f in rows
            if any(service in str(x).lower() for x in (f.get("services") or []) + (f.get("diagnostics") or []))
        ]
        if filtered:
            return filtered
    return rows


def dashboard_stats() -> dict[str, int]:
    def safe_rows(table_name: str, columns: str) -> list[dict]:
        try:
            return _rows(table(table_name).select(columns).execute())
        except Exception as exc:
            print(f"Dashboard data unavailable for {table_name}: {type(exc).__name__}: {exc}")
            return []

    referrals = safe_rows("referrals", "id,status")
    followups = safe_rows("followups", "id,status,due_date")
    alerts = safe_rows("alerts", "id,status,severity")
    facilities = safe_rows("facilities", "id,status")
    medicines = safe_rows("medicines", "id,quantity,minimum_threshold,expiry_date")
    patient_rows = safe_rows("patients", "id,risk_level,active")
    today = date.today().isoformat()
    emergency_alerts = sum(1 for a in alerts if a.get("status") == "OPEN" and a.get("severity") == "EMERGENCY")
    unassigned = 0
    try:
        active_assignments = {x.get("patient_id") for x in safe_rows("patient_assignments", "patient_id,status") if x.get("status") == "ACTIVE" and x.get("patient_id") is not None}
        unassigned = sum(1 for p in patient_rows if p.get("active", True) and p.get("id") not in active_assignments)
    except Exception: pass
    appointments = safe_rows("appointments", "id,scheduled_at,status")
    today_appointments = sum(1 for a in appointments if str(a.get("scheduled_at", ""))[:10] == today and a.get("status") not in {"CANCELLED", "COMPLETED"})
    shortages = 0
    for m in medicines:
        if int(m.get("quantity") or 0) <= int(m.get("minimum_threshold") or 0): shortages += 1
    return {
        "patients": len(patient_rows),
        "active_cases": sum(1 for p in patient_rows if p.get("active", True) and p.get("risk_level") in {"MEDIUM", "HIGH", "EMERGENCY"}),
        "high_risk": sum(1 for p in patient_rows if p.get("risk_level") in {"HIGH", "EMERGENCY"}),
        "emergency_alerts": emergency_alerts,
        "unassigned_patients": unassigned,
        "pending_referrals": sum(1 for r in referrals if r.get("status") not in {"CLOSED", "TREATMENT_COMPLETED"}),
        "overdue_followups": sum(1 for f in followups if f.get("status") == "PENDING" and f.get("due_date", "") < today),
        "today_appointments": today_appointments,
        "open_alerts": sum(1 for a in alerts if a.get("status") == "OPEN"),
        "facilities": len(facilities),
        "operational_facilities": sum(1 for f in facilities if f.get("status") == "OPERATIONAL"),
        "medicine_shortages": shortages,
        "out_of_stock": sum(1 for m in medicines if int(m.get("quantity") or 0) == 0),
    }

def serialize_patient(p: dict) -> dict:
    phc = get_facility(p.get("phc_id"))
    return {
        "id": p.get("id"),
        "patient_code": p.get("patient_code"),
        "name": p.get("name"),
        "age": p.get("age"),
        "gender": p.get("gender"),
        "language": p.get("preferred_language") or p.get("language"),
        "phone": p.get("phone"),
        "active": p.get("active", True),
        "village": p.get("village"),
        "latitude": p.get("latitude"),
        "longitude": p.get("longitude"),
        "risk_level": p.get("risk_level", "LOW"),
        "conditions": p.get("conditions") or [],
        "phc": phc.get("name") if phc else None,
        "created_at": p.get("created_at"),
        "updated_at": p.get("updated_at"),
    }


def patient_timeline(patient_id: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    sources = [
        ("consultations", "created_at", "CONSULTATION", lambda x: ("Consultation", x.get("summary") or x.get("symptoms"))),
        ("lab_reports", "created_at", "REPORT", lambda x: (x.get("filename") or "Medical report", x.get("ai_summary") or "Report uploaded")),
        ("referrals", "created_at", "REFERRAL", lambda x: (f"Referral {x.get('referral_code')}", f"{x.get('reason')} • {x.get('status')}")),
        ("appointments", "scheduled_at", "APPOINTMENT", lambda x: ("Appointment", f"{x.get('appointment_type')} • {x.get('status')}")),
        ("followups", "due_date", "FOLLOWUP", lambda x: ("Follow-up", f"{x.get('reason')} • {x.get('status')}")),
        ("alerts", "created_at", "ALERT", lambda x: (x.get("title") or "Alert", x.get("message"))),
        ("messages", "created_at", "MESSAGE", lambda x: (f"{x.get('direction','')} {x.get('message_type','')}", x.get("content") or "Message")),
        ("risk_events", "created_at", "RISK", lambda x: ("Risk change", f"{x.get('previous_risk')} → {x.get('new_risk')} • {x.get('reason') or ''}")),
        ("patient_assignments", "assigned_at", "ASSIGNMENT", lambda x: ("ASHA assignment", f"Worker {x.get('assignee_id')} • {x.get('status')} • {x.get('reason') or ''}")),
    ]
    for table_name, date_field, kind, render in sources:
        try:
            for x in _rows(table(table_name).select("*").eq("patient_id", patient_id).order(date_field, desc=True).limit(100).execute()):
                title, description = render(x)
                items.append({"date": x.get(date_field), "type": kind, "title": title, "description": description, "id": x.get("id")})
        except Exception as exc:
            print(f"Timeline source {table_name} unavailable: {type(exc).__name__}: {exc}")
    return sorted(items, key=lambda x: str(x.get("date") or ""), reverse=True)

def update_patient_location(patient: dict, latitude: float, longitude: float, accuracy_m: float | None) -> tuple[dict, dict[str, Any]]:
    groups = nearby_facility_groups(latitude, longitude, settings.nearby_facility_radius_km)
    results = groups["all"]
    payload: dict[str, Any] = {
        "latitude": latitude,
        "longitude": longitude,
        "location_accuracy_m": accuracy_m,
        "location_updated_at": utc_now(),
    }
    if results:
        gov = groups.get("nearest_government")
        if gov:
            payload["phc_id"] = gov[1]["id"]
        else:
            payload["phc_id"] = results[0][1]["id"]
    updated = update_one("patients", int(patient["id"]), payload)
    return updated, groups
