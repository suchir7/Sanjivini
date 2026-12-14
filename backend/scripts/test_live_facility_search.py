"""Offline contract test for live hospital search routing."""
import app.services.core as core


def fake_live(query, limit=10):
    return ({"lat": 16.30, "lon": 80.44, "formatted": "Guntur, Andhra Pradesh, India", "city": "Guntur"}, [
        {"name":"Live Hospital A","type":"HOSPITAL","address":"Guntur","contact":"0863-1234567","website":"https://example.org/a","distance_km":2.1},
        {"name":"Live Clinic B","type":"CLINIC","address":"Guntur","contact":"+919999999999","website":None,"distance_km":3.4},
    ][:limit])

core.__dict__["get_facility"] = lambda *_: None
import app.services.facility_discovery as fd
fd.discover_live_city_facilities = fake_live
core.facility_grounded_response.__globals__["discover_live_city_facilities"] = fake_live

out = core.facility_grounded_response({}, "top 10 hospitals in Guntur")
assert "Live Hospital A" in out
assert "0863-1234567" in out
assert "Live Clinic B" in out
assert "Live source: Geoapify" in out
print("LIVE_FACILITY_SEARCH_CONTRACT_OK")
