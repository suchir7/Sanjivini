from __future__ import annotations

import hashlib
import re
from typing import Any

import httpx

from app.core.config import settings
from app.core.supabase import upsert_many

GEOAPIFY_URL = "https://api.geoapify.com/v2/places"
GEOAPIFY_DETAILS_URL = "https://api.geoapify.com/v2/place-details"
USER_AGENT = "Sanjivini-SIH-Health-Care-Coordinator/4.0"


def _text(*values: Any) -> str:
    return " ".join(str(v or "") for v in values).strip()


def _ownership_from_text(name: str, category: str = "", operator: str = "") -> str:
    hay = _text(name, category, operator).lower()
    if re.search(r"\b(govt|government|public|state|municipal|phc|primary health|chc|community health|sub centre|sub-center|district hospital|rural hospital|area hospital|civil hospital)\b", hay):
        return "GOVERNMENT"
    if re.search(r"\b(private|clinic|nursing home|corporate)\b", hay):
        return "PRIVATE"
    return "UNKNOWN"


def _level(name: str, category: str, care_type: str = "") -> str:
    hay = _text(name, category, care_type).upper()
    patterns = (
        ("DISTRICT_HOSPITAL", "DISTRICT HOSPITAL"),
        ("RURAL_HOSPITAL", "RURAL HOSPITAL"),
        ("AREA_HOSPITAL", "AREA HOSPITAL"),
        ("COMMUNITY_HEALTH_CENTRE", "COMMUNITY HEALTH"),
        ("CHC", "CHC"),
        ("PRIMARY_HEALTH_CENTRE", "PRIMARY HEALTH"),
        ("PHC", "PHC"),
        ("SUB_CENTRE", "SUB CENTRE"),
        ("SUB_CENTRE", "SUB-CENTRE"),
    )
    for level, token in patterns:
        if token in hay:
            return level
    if "CLINIC" in hay or "PRAXIS" in hay or "POLY CLINIC" in hay:
        return "CLINIC"
    if "HOSPITAL" in hay:
        return "HOSPITAL"
    return "HEALTHCARE_FACILITY"


def _geoapify_item(feature: dict[str, Any]) -> dict[str, Any] | None:
    p = feature.get("properties") or {}
    name = p.get("name") or p.get("address_line1") or p.get("formatted")
    lat, lon = p.get("lat"), p.get("lon")
    if not name or lat is None or lon is None:
        return None

    categories = p.get("categories") or []
    categories_text = ",".join(map(str, categories)) if isinstance(categories, list) else str(categories)

    # Geoapify exposes OSM-derived raw tags under properties.datasource.raw.
    datasource = p.get("datasource") or {}
    raw = datasource.get("raw") or {}
    operator = p.get("operator") or raw.get("operator") or raw.get("operator:type") or ""

    ownership = _ownership_from_text(str(name), categories_text, str(operator))
    place_id = str(p.get("place_id") or hashlib.sha1(f"{name}|{lat}|{lon}".encode()).hexdigest()[:20])

    is_hospital = any("hospital" in str(c).lower() for c in categories)
    is_clinic = any("clinic" in str(c).lower() or "praxis" in str(c).lower() for c in categories)

    address = p.get("formatted") or _text(p.get("address_line1"), p.get("address_line2"))
    district = p.get("district") or p.get("state_district") or p.get("county") or p.get("city") or "Unknown"
    state = p.get("state") or "Unknown"
    phone = p.get("contact:phone") or p.get("phone") or p.get("contact_phone") or raw.get("phone") or "Not listed"

    return {
        "place_id": place_id,
        "facility_code": f"GEO-{place_id}",
        "name": str(name)[:180],
        "type": "HOSPITAL" if is_hospital else "CLINIC" if is_clinic else "HEALTHCARE",
        "district": str(district)[:120],
        "state": str(state)[:120],
        "mandal": p.get("county") or p.get("municipality") or p.get("subdistrict"),
        "village": p.get("village") or p.get("town") or p.get("city"),
        "latitude": float(lat),
        "longitude": float(lon),
        "contact": str(phone)[:120],
        "services": ["Hospital care"] if is_hospital else ["Outpatient care"] if is_clinic else ["General healthcare"],
        "diagnostics": [],
        "beds": 0,
        "occupied_beds": 0,
        "staff_count": 0,
        "emergency_available": False,
        "status": "OPERATIONAL",
        "ownership_type": ownership,
        "facility_level": _level(str(name), categories_text),
        "source": "Geoapify",
        "address": str(address)[:300],
        "website": p.get("website") or raw.get("website"),
        "opening_hours": p.get("opening_hours") or raw.get("opening_hours"),
        "phone_source": "Geoapify Places" if phone and str(phone) != "Not listed" else None,
    }


def _enrich_live_details(items: list[dict[str, Any]], client: httpx.Client) -> None:
    """Enrich the leading live results with Geoapify Place Details."""
    for item in items[:12]:
        place_id = item.get("place_id")
        if not place_id:
            continue
        try:
            response = client.get(GEOAPIFY_DETAILS_URL, params={
                "apiKey": settings.geoapify_api_key, "id": place_id, "features": "details", "lang": "en"
            })
            response.raise_for_status()
            features = (response.json() or {}).get("features") or []
            details = next((x.get("properties") or {} for x in features if (x.get("properties") or {}).get("feature_type") == "details"), {})
            contact = details.get("contact") or {}
            phone = contact.get("phone") or ((contact.get("phone_other") or [None])[0])
            if phone:
                item["contact"] = str(phone)[:120]
                item["phone_source"] = "Geoapify Place Details"
            website = details.get("website") or ((details.get("website_other") or [None])[0])
            if website:
                item["website"] = website
            if details.get("opening_hours"):
                item["opening_hours"] = details["opening_hours"]
        except Exception as exc:
            print(f"Geoapify details skipped for {item.get('name')}: {type(exc).__name__}: {exc}")


def discover_geoapify(lat: float, lon: float, radius_km: float) -> list[dict[str, Any]]:
    """Discover live hospitals/clinics from Geoapify.

    Returns [] on any provider failure so the caller can fall back to the
    imported official hospital directory without blocking Telegram.
    """
    if not settings.geoapify_api_key:
        print("Geoapify: API key missing")
        return []

    radius_m = max(1000, min(int(radius_km * 1000), 50000))
    params = {
        "apiKey": settings.geoapify_api_key,
        # Keep the live result focused on hospitals and clinics. A broad
        # healthcare query can return unrelated healthcare POIs.
        "categories": "healthcare.hospital,healthcare.clinic_or_praxis",
        "filter": f"circle:{lon},{lat},{radius_m}",
        "bias": f"proximity:{lon},{lat}",
        "limit": min(max(settings.geoapify_places_limit, 20), 100),
        "lang": "en",
    }

    try:
        timeout = httpx.Timeout(
            connect=3.5,
            read=settings.geoapify_timeout_seconds,
            write=4.0,
            pool=3.5,
        )
        with httpx.Client(
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        ) as client:
            response = client.get(GEOAPIFY_URL, params=params)
            print(f"Geoapify: HTTP {response.status_code}, radius={radius_km:g}km")
            response.raise_for_status()
            features = (response.json() or {}).get("features") or []

            out: list[dict[str, Any]] = []
        seen: set[tuple[str, tuple[float, float]]] = set()
        for feature in features:
            item = _geoapify_item(feature)
            if not item:
                continue
            key = (
                re.sub(r"[^a-z0-9]+", "", item["name"].lower()),
                (round(item["latitude"], 5), round(item["longitude"], 5)),
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(item)

        # Enrich only the leading results; Place Details exposes phone/website when
        # those fields are available in the live source.
        try:
            with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as details_client:
                _enrich_live_details(out, details_client)
        except Exception as exc:
            print(f"Geoapify details enrichment unavailable: {type(exc).__name__}: {exc}")
        print(f"Geoapify: {len(out)} hospitals/clinics discovered; leading results enriched")
        return out

    except httpx.HTTPStatusError as exc:
        print(f"Geoapify HTTP error: {exc.response.status_code}: {exc.response.text[:500]}")
        return []
    except Exception as exc:
        print(f"Geoapify facility discovery unavailable: {type(exc).__name__}: {exc}")
        return []


def discover_nearby(lat: float, lon: float, radius_km: float, state_hint: str = "") -> list[dict[str, Any]]:
    return discover_geoapify(lat, lon, radius_km)



def geocode_location(query: str) -> dict[str, Any] | None:
    """Resolve a user-supplied city/place into live coordinates using Geoapify."""
    if not settings.geoapify_api_key or not query.strip():
        return None
    try:
        with httpx.Client(timeout=httpx.Timeout(8.0, connect=3.5), headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
            r=client.get("https://api.geoapify.com/v1/geocode/search", params={
                "apiKey":settings.geoapify_api_key,"text":query.strip(),"type":"city","limit":5,"format":"json","lang":"en"
            })
            r.raise_for_status()
            results=(r.json() or {}).get("results") or []
            if not results:
                return None
            # Prefer a high-confidence Indian result when the user omitted the country.
            results=sorted(results,key=lambda x:(x.get("country_code") != "in", -(x.get("rank",{}).get("confidence",0) or 0)))
            x=results[0]
            if x.get("lat") is None or x.get("lon") is None:
                return None
            return {"lat":float(x["lat"]),"lon":float(x["lon"]),"formatted":x.get("formatted"),"city":x.get("city") or x.get("name"),"state":x.get("state"),"country":x.get("country")}
    except Exception as exc:
        print(f"Geoapify geocoding unavailable: {type(exc).__name__}: {exc}")
        return None

def discover_live_city_facilities(query: str, limit: int = 10) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Find live hospitals/clinics for an arbitrary city/place, independent of the local DB cache."""
    location=geocode_location(query)
    if not location:
        return None, []
    items=discover_geoapify(location["lat"],location["lon"],50.0)
    # Prefer actual hospitals over generic clinics, then data-rich records, then distance.
    def score(x):
        t=str(x.get("type") or "").upper(); richness=sum(bool(x.get(k)) for k in ("contact","website","address","opening_hours"))
        hospital=2 if t=="HOSPITAL" else 1
        return (hospital, richness, -float(x.get("distance_km") or 0))
    # discover_geoapify doesn't attach distance; compute it here.
    from math import radians,sin,cos,asin,sqrt
    def dist(a,b,c,d):
        R=6371.0; dlat=radians(c-a); dlon=radians(d-b); h=sin(dlat/2)**2+cos(radians(a))*cos(radians(c))*sin(dlon/2)**2; return 2*R*asin(sqrt(h))
    for x in items:
        x["distance_km"]=round(dist(location["lat"],location["lon"],x["latitude"],x["longitude"]),1)
    items.sort(key=score,reverse=True)
    return location, items[:max(1,min(limit,20))]

def persist_discovered(items: list[dict[str, Any]]) -> None:
    """Best-effort live cache. Never blocks the patient's location response."""
    if not items:
        return
    try:
        upsert_many("facilities", items, "facility_code")
    except Exception as exc:
        print(f"Facility live-cache skipped: {type(exc).__name__}: {exc}")


def reverse_admin(lat: float, lon: float) -> dict[str, str]:
    return {"village": "", "mandal": "", "district": "", "state": ""}
